#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMPDIR_T="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_T"' EXIT

TMUX_LOG="$TMPDIR_T/tmux.log"
CAPTURE_COUNT="$TMPDIR_T/capture-count"
CANONICAL_DIRECTORCTL="$TMPDIR_T/bin/directorctl"
printf '0\n' >"$CAPTURE_COUNT"
DIRECTORCTL_INSTALL_PATH="$CANONICAL_DIRECTORCTL" "$REPO_ROOT/scripts/install-directorctl" >/dev/null

cat >"$TMPDIR_T/tmux" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
LOG_PATH="${TMUX_LOG_PATH:?}"
COUNT_PATH="${TMUX_CAPTURE_COUNT_PATH:?}"
cmd="${1:-}"
shift || true
case "$cmd" in
  display-message)
    if [ "${*: -1}" = "#{pane_in_mode}" ]; then
      printf '0\n'
      exit 0
    fi
    echo "unexpected tmux display-message args: $*" >&2
    exit 1
    ;;
  capture-pane)
    count="$(cat "$COUNT_PATH")"
    count=$((count + 1))
    printf '%s\n' "$count" >"$COUNT_PATH"
    if [ "$count" -lt 2 ]; then
      cat <<'PANE'
old output
Codex
> New ticket for you: PGU-215 -- Submit
PANE
    else
      cat <<'PANE'
old output
Codex
Working
esc to interrupt
PANE
    fi
    ;;
  send-keys)
    printf '%s\n' "$*" >>"$LOG_PATH"
    ;;
  *)
    echo "unexpected tmux command: $cmd" >&2
    exit 1
    ;;
esac
EOF
chmod +x "$TMPDIR_T/tmux"

python3 - <<'PY' "$REPO_ROOT" "$TMPDIR_T" "$TMUX_LOG" "$CAPTURE_COUNT" "$CANONICAL_DIRECTORCTL"
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
tmpdir = Path(sys.argv[2])
tmux_log = Path(sys.argv[3])
directorctl = Path(sys.argv[5])
sys.path.insert(0, str(root))

from scripts.ticket_board.notify_listener import DirectorctlSender

payload = "New ticket for you: PGU-215 -- Submit"
env = os.environ.copy()
env["PATH"] = f"{tmpdir}:{env['PATH']}"
env["TMUX_LOG_PATH"] = str(tmux_log)
env["TMUX_CAPTURE_COUNT_PATH"] = sys.argv[4]
env["DIRECTORCTL_ENTER_DELAY"] = "0"

import subprocess

original_run = subprocess.run

def run_with_env(args, **kwargs):
    merged = dict(kwargs.pop("env", os.environ.copy()))
    merged["PATH"] = env["PATH"]
    merged["TMUX_LOG_PATH"] = env["TMUX_LOG_PATH"]
    merged["TMUX_CAPTURE_COUNT_PATH"] = env["TMUX_CAPTURE_COUNT_PATH"]
    merged["DIRECTORCTL_ENTER_DELAY"] = env["DIRECTORCTL_ENTER_DELAY"]
    kwargs["env"] = merged
    return original_run(args, **kwargs)

try:
    subprocess.run = run_with_env
    DirectorctlSender(str(directorctl))("pgu-ops:0.0", payload)
finally:
    subprocess.run = original_run
PY

payload_sends="$(grep -c -- "-l New ticket for you: PGU-215 -- Submit" "$TMUX_LOG")"
enter_sends="$(grep -c -- " Enter$" "$TMUX_LOG")"

if [ "$payload_sends" -ne 1 ]; then
    echo "FAIL: expected one payload send, saw $payload_sends" >&2
    cat "$TMUX_LOG" >&2
    exit 1
fi
if [ "$enter_sends" -ne 1 ]; then
    echo "FAIL: expected one Enter submission, saw $enter_sends" >&2
    cat "$TMUX_LOG" >&2
    exit 1
fi
if [ "$(cat "$CAPTURE_COUNT")" -lt 2 ]; then
    echo "FAIL: directorctl did not verify submit transition" >&2
    exit 1
fi

printf '0\n' >"$CAPTURE_COUNT"
diagnostic_output="$(
  PATH="$TMPDIR_T:$PATH" \
  TMUX_LOG_PATH="$TMUX_LOG" \
  TMUX_CAPTURE_COUNT_PATH="$CAPTURE_COUNT" \
  DIRECTORCTL_ENTER_DELAY=0 \
  DIRECTORCTL_DIAGNOSTICS=1 \
  "$CANONICAL_DIRECTORCTL" send pgu-ops:0.0 "PGU-482 diagnostic smoke"
)"
if ! grep -q 'directorctl: diagnostic ' <<<"$diagnostic_output"; then
    echo "FAIL: directorctl did not emit diagnostic JSON" >&2
    echo "$diagnostic_output" >&2
    exit 1
fi

>"$TMUX_LOG"
printf '0\n' >"$CAPTURE_COUNT"

cat >"$TMPDIR_T/tmux" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
LOG_PATH="${TMUX_LOG_PATH:?}"
COUNT_PATH="${TMUX_CAPTURE_COUNT_PATH:?}"
cmd="${1:-}"
shift || true
case "$cmd" in
  display-message)
    if [ "${*: -1}" = "#{pane_in_mode}" ]; then
      printf '0\n'
      exit 0
    fi
    echo "unexpected tmux display-message args: $*" >&2
    exit 1
    ;;
  capture-pane)
    count="$(cat "$COUNT_PATH")"
    count=$((count + 1))
    printf '%s\n' "$count" >"$COUNT_PATH"
    if [ "$count" -lt 3 ]; then
      cat <<'PANE'
old output
──────────────────────────────────────────────────────────────────────────────────────────── Director ──
❯ human is typing a message
────────────────────────────────────────────────────────────────────────────────────────────────────────
PANE
    else
      cat <<'PANE'
old output
Working
esc to interrupt
PANE
    fi
    ;;
  send-keys)
    printf '%s\n' "$*" >>"$LOG_PATH"
    ;;
  *)
    echo "unexpected tmux command: $cmd" >&2
    exit 1
    ;;
esac
EOF
chmod +x "$TMPDIR_T/tmux"

python3 - <<'PY' "$REPO_ROOT" "$TMPDIR_T" "$TMUX_LOG" "$CAPTURE_COUNT" "$CANONICAL_DIRECTORCTL"
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
tmpdir = Path(sys.argv[2])
tmux_log = Path(sys.argv[3])
directorctl = Path(sys.argv[5])
sys.path.insert(0, str(root))

from scripts.ticket_board.notify_listener import DirectorctlSender

payload = "PGU-219 -- Busy director bounded delivery"
env = os.environ.copy()
env["PATH"] = f"{tmpdir}:{env['PATH']}"
env["TMUX_LOG_PATH"] = str(tmux_log)
env["TMUX_CAPTURE_COUNT_PATH"] = sys.argv[4]
env["DIRECTORCTL_ENTER_DELAY"] = "0"

import subprocess

original_run = subprocess.run

def run_with_env(args, **kwargs):
    merged = dict(kwargs.pop("env", os.environ.copy()))
    merged["PATH"] = env["PATH"]
    merged["TMUX_LOG_PATH"] = env["TMUX_LOG_PATH"]
    merged["TMUX_CAPTURE_COUNT_PATH"] = env["TMUX_CAPTURE_COUNT_PATH"]
    merged["DIRECTORCTL_ENTER_DELAY"] = env["DIRECTORCTL_ENTER_DELAY"]
    kwargs["env"] = merged
    return original_run(args, **kwargs)

# SYRD-944: the listener's send never types into the Director's half-written message: directorctl holds it (75),
# typing nothing, where it used to deliver anyway after its bounded wait.
try:
    subprocess.run = run_with_env
    try:
        DirectorctlSender(str(directorctl))("pgu-director:0.0", payload)
    except subprocess.CalledProcessError as exc:
        assert exc.returncode == 75, f"the listener's send is held, not failed: {exc.returncode} {exc.stderr}"
    else:
        raise AssertionError("the listener's send typed into the Director's draft")
finally:
    subprocess.run = original_run
PY

if grep -q -- "-l PGU-219 -- Busy director bounded delivery" "$TMUX_LOG"; then
    echo "FAIL: the listener's send typed into the Director's draft" >&2
    cat "$TMUX_LOG" >&2
    exit 1
fi

# directorctl run by hand (no DIRECTORCTL_HOLD_DRAFT) keeps its bounded wait: a pane-to-Director escalation is
# delivered after it rather than starved (SYRD-219).
printf '0\n' >"$CAPTURE_COUNT"
PATH="$TMPDIR_T:$PATH" TMUX_LOG_PATH="$TMUX_LOG" TMUX_CAPTURE_COUNT_PATH="$CAPTURE_COUNT" DIRECTORCTL_ENTER_DELAY=0 \
  DIRECTORCTL_DIRECTOR_TYPING_MAX_ATTEMPTS=0 TICKET_BOARD_PROJECT=pgu \
  "$CANONICAL_DIRECTORCTL" send pgu-director:0.0 "PGU-219 -- Busy director bounded delivery" >/dev/null 2>&1 || true
if ! grep -q -- "-l PGU-219 -- Busy director bounded delivery" "$TMUX_LOG"; then
    echo "FAIL: busy director bounded delivery did not send payload" >&2
    cat "$TMUX_LOG" >&2
    exit 1
fi

echo "ticket_board_notify_listener_directorctl_submit_test: ok"
