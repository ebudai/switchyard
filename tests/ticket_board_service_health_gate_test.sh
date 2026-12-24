#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMPDIR_T="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_T"' EXIT
export TICKET_BOARD_POLKIT_APPROVAL_USER=user

make_source_repo() {
    local source_repo="$1"
    git init "$source_repo" >/dev/null
    git -C "$source_repo" config user.name Test
    git -C "$source_repo" config user.email test@example.com
    mkdir -p "$source_repo/scripts"
    printf '#!/usr/bin/env python3\nprint("old board")\n' >"$source_repo/scripts/ticket-board.py"
    chmod +x "$source_repo/scripts/ticket-board.py"
    git -C "$source_repo" add scripts/ticket-board.py
    git -C "$source_repo" commit -m "old release" >/dev/null
}

commit_new_release() {
    local source_repo="$1"
    printf '#!/usr/bin/env python3\nprint("new board")\n' >"$source_repo/scripts/ticket-board.py"
    chmod +x "$source_repo/scripts/ticket-board.py"
    git -C "$source_repo" add scripts/ticket-board.py
    git -C "$source_repo" commit -m "new release" >/dev/null
}

install_mocks() {
    local mockdir="$1"
    mkdir -p "$mockdir"

    cat >"$mockdir/loginctl" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "list-sessions" && "${2:-}" == "--no-legend" ]]; then
    printf '3 1000 user seat0\n'
    exit 0
fi
if [[ "${1:-}" == "show-session" && "${3:-}" == "-p" && "${5:-}" == "--value" ]]; then
    case "${4:-}" in
        Active) printf 'yes\n' ;;
        Remote) printf 'no\n' ;;
        Type) printf 'wayland\n' ;;
        *) exit 1 ;;
    esac
    exit 0
fi
exit 1
EOF
    chmod +x "$mockdir/loginctl"

    cat >"$mockdir/systemctl" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf 'systemctl:%s\n' "$*" >>"$TICKET_BOARD_HEALTH_GATE_LOG"
if [[ "$*" == "--user list-unit-files pgu-ticket-board-notify-listener.service" ]]; then
    exit 1  # this host has no notify listener: its deploys are about the board's health (SYRD-95 checks a listener's)
fi
if [[ "${1:-}" == "show" && "${2:-}" == "pgu-ticket-board.service" && "${3:-}" == "-p" && "${4:-}" == "FragmentPath" && "${5:-}" == "--value" ]]; then
    printf '%s\n' "$TICKET_BOARD_HEALTH_GATE_UNIT"
fi
if [[ "$*" == "reset-failed pgu-ticket-board.service" && -n "${TICKET_BOARD_HEALTH_GATE_SERVED:-}" ]]; then
    rm -f "$TICKET_BOARD_HEALTH_GATE_SERVED.refused"
fi
if [[ "$*" == "restart pgu-ticket-board.service" && -n "${TICKET_BOARD_HEALTH_GATE_SERVED:-}" ]]; then
    # The board serves the release its installed unit's program resolves to when it starts (SYRD-1095).
    restarts="$(grep -c '^systemctl:restart pgu-ticket-board.service$' "$TICKET_BOARD_HEALTH_GATE_LOG")"
    # A refused restart stays refused, as systemd's start limit does, until `reset-failed` (SYRD-1095).
    if [[ "$restarts" == "${TICKET_BOARD_HEALTH_GATE_FAIL_RESTART:-}" ]]; then
        touch "$TICKET_BOARD_HEALTH_GATE_SERVED.refused"
    fi
    if [[ -e "$TICKET_BOARD_HEALTH_GATE_SERVED.refused" ]]; then
        echo "Job for pgu-ticket-board.service failed because start of the service was attempted too often." >&2
        exit 1
    fi
    program="$(sed -n 's|^ExecStart=[^ ]* \([^ ]*\) .*|\1|p' "$TICKET_BOARD_HEALTH_GATE_UNIT")"
    basename "$(dirname "$(dirname "$(readlink -f "$program")")")" >"$TICKET_BOARD_HEALTH_GATE_SERVED"
fi
if [[ "${1:-}" == "start" && "${2:-}" == "pgu-ticket-board-canary.service" ]]; then
    # shellcheck source=/dev/null
    source "$TICKET_BOARD_HEALTH_GATE_CANARY_ENV"
    printf 'mock canary boot log\n' >>"$BOARD_CANARY_LOG"
    socket_parent="$(dirname "$BOARD_CANARY_SOCKET")"
    socket_parent_mode="$(stat -c %a "$socket_parent")"
    socket_parent_other="${socket_parent_mode: -1}"
    case "$socket_parent_other" in
        3|7)
            ;;
        *)
            echo "canary socket parent is not writable/traversable by boardsvc: $socket_parent mode $socket_parent_mode" >&2
            exit 1
            ;;
    esac
    case "$BOARD_CANARY_ASSET_DIR" in
        /tmp/*)
            ;;
        *)
            echo "canary asset dir is not under /tmp: $BOARD_CANARY_ASSET_DIR" >&2
            exit 1
            ;;
    esac
fi
EOF
    chmod +x "$mockdir/systemctl"

    cat >"$mockdir/systemd-run" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
echo "systemd-run must not be used for the board deploy canary: $*" >&2
exit 98
EOF
    chmod +x "$mockdir/systemd-run"

    cat >"$mockdir/python3" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "-I" && "${2:-}" == "-" ]]; then shift; fi  # isolated since SYRD-1143
if [[ "${1:-}" == "-" ]]; then
    url="${2:-}"
    expected_build_id="${4:-}"
    cat >/dev/null
    # Three checks share this shape. The smoke's last argument is the second address it reads (SYRD-896), the commit
    # cache's reads client-config (SYRD-251), and the build check's is the release it expects.
    if [[ "$url" == */api/client-config ]]; then
        printf 'commit-cache:%s\n' "$url" >>"$TICKET_BOARD_HEALTH_GATE_LOG"
        exit 0
    fi
    if [[ "$expected_build_id" == http://* ]]; then
        expected_build_id=""
    fi
    if [[ -n "$expected_build_id" ]]; then
        printf 'build-id:%s:%s\n' "$url" "$expected_build_id" >>"$TICKET_BOARD_HEALTH_GATE_LOG"
        actual_build_id="${TICKET_BOARD_HEALTH_GATE_LIVE_BUILD_ID:-$expected_build_id}"
        if [[ -n "${TICKET_BOARD_HEALTH_GATE_SERVED:-}" ]]; then
            actual_build_id="$(cat "$TICKET_BOARD_HEALTH_GATE_SERVED")"
        fi
        if [[ "$actual_build_id" != "$expected_build_id" ]]; then
            echo "ticket-board live build-id check failed for $url: build_id '$actual_build_id' != expected '$expected_build_id'" >&2
            exit 1
        fi
        exit 0
    fi
    printf 'smoke:%s\n' "$url" >>"$TICKET_BOARD_HEALTH_GATE_LOG"
    # A board that answers /api/build and cannot reach its database (SYRD-1095): the smoke's second address.
    if [[ -n "${TICKET_BOARD_FAIL_LIVE_DATABASE:-}" && "${4:-}" == http://*:8770/* ]]; then
        exit 1
    fi
    if [[ -f "${TICKET_BOARD_FAIL_CANARY_SMOKE_FILE:-}" && "$url" == *:19001/* ]]; then
        exit 1
    fi
    if [[ -f "${TICKET_BOARD_FAIL_LIVE_SMOKE_ONCE:-}" && "$url" == *:8770/* ]]; then
        rm -f "$TICKET_BOARD_FAIL_LIVE_SMOKE_ONCE"
        exit 1
    fi
    exit 0
fi
exec /usr/bin/python3 "$@"
EOF
    chmod +x "$mockdir/python3"
}

# Install a production unit and commit the same one to the source, so the release being deployed ships the unit that is
# installed. Since SYRD-173 a release with no unit of its own is refused before the canary, and nothing below was reached.
ship_installed_unit() {
    BOARD_ROOT="$DEPLOY_ROOT" SOURCE_REPO="$SOURCE_REPO" DEPLOY_REF=HEAD TICKET_BOARD_SKIP_MIGRATIONS=1 \
        "$REPO_ROOT/scripts/ticket-board-service.sh" render-unit >"$SYSTEM_UNIT_PATH"
    mkdir -p "$SOURCE_REPO/deploy/systemd"
    cp "$SYSTEM_UNIT_PATH" "$SOURCE_REPO/deploy/systemd/pgu-ticket-board.service.boardsvc"
    git -C "$SOURCE_REPO" add deploy/systemd/pgu-ticket-board.service.boardsvc
    git -C "$SOURCE_REPO" commit -m "production unit" >/dev/null
}

run_service() {
    local source_repo="$1"
    local deploy_root="$2"
    local skip_socket_verify="${TICKET_BOARD_SKIP_POST_DEPLOY_SOCKET_VERIFY:-1}"
    shift 2
    PATH="$MOCKDIR:/usr/bin:/bin" \
    TICKET_BOARD_HEALTH_GATE_LOG="$LOGFILE" \
    TICKET_BOARD_HEALTH_GATE_UNIT="$SYSTEM_UNIT_PATH" \
    TICKET_BOARD_FAIL_CANARY_SMOKE_FILE="$FAIL_CANARY_FILE" \
    TICKET_BOARD_FAIL_LIVE_SMOKE_ONCE="${TICKET_BOARD_FAIL_LIVE_SMOKE_ONCE:-}" \
    TICKET_BOARD_SYSTEM_UNIT_PATH="$SYSTEM_UNIT_PATH" \
    TICKET_BOARD_SYSTEM_UNIT_HASH_RECORD="$HASH_RECORD" \
    TICKET_BOARD_HEALTH_GATE_CANARY_ENV="$deploy_root/canary.env" \
    TICKET_BOARD_HEALTH_GATE_LIVE_BUILD_ID="${TICKET_BOARD_HEALTH_GATE_LIVE_BUILD_ID:-}" \
    TICKET_BOARD_SKIP_POST_DEPLOY_SOCKET_VERIFY="$skip_socket_verify" \
    TICKET_BOARD_SKIP_MIGRATIONS=1 \
    BOARD_CANARY_PORT=19001 \
    BOARD_CANARY_TIMEOUT_SECONDS=1 \
    BOARD_SMOKE_TIMEOUT_SECONDS=1 \
    BOARD_ROOT="$deploy_root" \
    SOURCE_REPO="$source_repo" \
    DEPLOY_REF=HEAD \
        "$REPO_ROOT/scripts/ticket-board-service.sh" "$@"
}

SOURCE_REPO="$TMPDIR_T/source"
DEPLOY_ROOT="$TMPDIR_T/live"
MOCKDIR="$TMPDIR_T/mockbin"
LOGFILE="$TMPDIR_T/health-gate.log"
SYSTEM_UNIT_PATH="$TMPDIR_T/systemd/pgu-ticket-board.service"
HASH_RECORD="$TMPDIR_T/system-unit.sha256"
FAIL_CANARY_FILE="$TMPDIR_T/fail-canary"
mkdir -p "$(dirname "$SYSTEM_UNIT_PATH")"
touch "$SYSTEM_UNIT_PATH"
install_mocks "$MOCKDIR"
make_source_repo "$SOURCE_REPO"

ship_installed_unit
run_service "$SOURCE_REPO" "$DEPLOY_ROOT" deploy >/dev/null
old_current="$(readlink -f "$DEPLOY_ROOT/current")"
commit_new_release "$SOURCE_REPO"

: >"$LOGFILE"
touch "$FAIL_CANARY_FILE"
if run_service "$SOURCE_REPO" "$DEPLOY_ROOT" deploy-restart >"$TMPDIR_T/canary-fail.out" 2>"$TMPDIR_T/canary-fail.err"; then
    echo "FAIL: deploy-restart should fail when the pre-flight canary fails" >&2
    cat "$LOGFILE" >&2 || true
    exit 1
fi
rm -f "$FAIL_CANARY_FILE"
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$old_current" ]] || {
    echo "FAIL: failed canary changed the live current symlink" >&2
    exit 1
}
grep -q '^systemctl:start pgu-ticket-board-canary.service$' "$LOGFILE" || {
    echo "FAIL: canary did not run through the fixed systemd service" >&2
    cat "$LOGFILE" >&2
    exit 1
}
grep -q '^systemctl:stop pgu-ticket-board-canary.service$' "$LOGFILE" || {
    echo "FAIL: failed canary did not stop the fixed systemd service" >&2
    cat "$LOGFILE" >&2
    exit 1
}
grep -q '^BOARD_CANARY_RELEASE_DIR=' "$DEPLOY_ROOT/canary.env" || {
    echo "FAIL: deploy did not write the canary environment file" >&2
    cat "$DEPLOY_ROOT/canary.env" >&2 || true
    exit 1
}
grep -q '^BOARD_CANARY_ASSET_DIR="/tmp/' "$DEPLOY_ROOT/canary.env" || {
    echo "FAIL: canary environment did not use an explicit temporary assets directory" >&2
    cat "$DEPLOY_ROOT/canary.env" >&2
    exit 1
}
grep -q 'canary: mock canary boot log' "$TMPDIR_T/canary-fail.err" || {
    echo "FAIL: failed canary did not surface captured canary log output" >&2
    cat "$TMPDIR_T/canary-fail.err" >&2
    exit 1
}
if grep -q 'systemctl:restart pgu-ticket-board.service' "$LOGFILE"; then
    echo "FAIL: failed canary should not restart the live service" >&2
    cat "$LOGFILE" >&2
    exit 1
fi

: >"$LOGFILE"
run_service "$SOURCE_REPO" "$DEPLOY_ROOT" deploy-restart >/dev/null
new_current="$(readlink -f "$DEPLOY_ROOT/current")"
[[ "$new_current" != "$old_current" ]] || {
    echo "FAIL: healthy deploy did not advance the current symlink" >&2
    exit 1
}
grep -q 'systemctl:restart pgu-ticket-board.service' "$LOGFILE" || {
    echo "FAIL: healthy deploy did not restart the live service" >&2
    cat "$LOGFILE" >&2
    exit 1
}
grep -q "build-id:http://127.0.0.1:8770/api/build:$(basename "$new_current")" "$LOGFILE" || {
    echo "FAIL: healthy deploy did not verify the live board build id" >&2
    cat "$LOGFILE" >&2
    exit 1
}

printf '#!/usr/bin/env python3\nprint("stale-process board")\n' >"$SOURCE_REPO/scripts/ticket-board.py"
git -C "$SOURCE_REPO" add scripts/ticket-board.py
git -C "$SOURCE_REPO" commit -m "stale-process release" >/dev/null
: >"$LOGFILE"
export TICKET_BOARD_HEALTH_GATE_LIVE_BUILD_ID="$(basename "$new_current")"
if run_service "$SOURCE_REPO" "$DEPLOY_ROOT" deploy-restart >"$TMPDIR_T/stale-process.out" 2>"$TMPDIR_T/stale-process.err"; then
    echo "FAIL: deploy-restart should fail when the live board still reports the previous build id" >&2
    exit 1
fi
unset TICKET_BOARD_HEALTH_GATE_LIVE_BUILD_ID
grep -q 'live build-id check failed' "$TMPDIR_T/stale-process.err" || {
    echo "FAIL: stale live process failure did not report the build-id mismatch" >&2
    cat "$TMPDIR_T/stale-process.err" >&2
    exit 1
}
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$new_current" ]] || {
    echo "FAIL: stale live process failure did not roll back current" >&2
    exit 1
}
restart_count="$(grep -c 'systemctl:restart pgu-ticket-board.service' "$LOGFILE" || true)"
[[ "$restart_count" == "2" ]] || {
    echo "FAIL: stale live process rollback should restart once for deploy and once after restoring previous release, saw $restart_count" >&2
    cat "$LOGFILE" >&2
    exit 1
}

printf '#!/usr/bin/env python3\nprint("newer board")\n' >"$SOURCE_REPO/scripts/ticket-board.py"
git -C "$SOURCE_REPO" add scripts/ticket-board.py
git -C "$SOURCE_REPO" commit -m "newer release" >/dev/null
: >"$LOGFILE"
FAIL_ONCE="$TMPDIR_T/fail-live-once"
touch "$FAIL_ONCE"
export TICKET_BOARD_FAIL_LIVE_SMOKE_ONCE="$FAIL_ONCE"
if run_service "$SOURCE_REPO" "$DEPLOY_ROOT" deploy-restart >"$TMPDIR_T/rollback.out" 2>"$TMPDIR_T/rollback.err"; then
    echo "FAIL: deploy-restart should exit nonzero after rolling back a failed post-restart smoke" >&2
    exit 1
fi
unset TICKET_BOARD_FAIL_LIVE_SMOKE_ONCE
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$new_current" ]] || {
    echo "FAIL: post-restart smoke failure did not roll back current" >&2
    exit 1
}
restart_count="$(grep -c 'systemctl:restart pgu-ticket-board.service' "$LOGFILE" || true)"
[[ "$restart_count" == "2" ]] || {
    echo "FAIL: rollback should restart once for deploy and once after restoring previous release, saw $restart_count" >&2
    cat "$LOGFILE" >&2
    exit 1
}

printf '#!/usr/bin/env python3\nprint("socketless board")\n' >"$SOURCE_REPO/scripts/ticket-board.py"
git -C "$SOURCE_REPO" add scripts/ticket-board.py
git -C "$SOURCE_REPO" commit -m "socketless release" >/dev/null
: >"$LOGFILE"
export TICKET_BOARD_SKIP_POST_DEPLOY_SOCKET_VERIFY=0
BOARD_UNIX_SOCKET="$TMPDIR_T/missing-runtime/ticket-board.sock" ship_installed_unit
# A deploy whose unit changed is root's, which hands over a readable copy of the unit it installed: the restart is
# judged by that copy, going forward and rolling back (SYRD-126), not by what the previous release ships.
cp "$SYSTEM_UNIT_PATH" "$TMPDIR_T/reviewed.service"
export TICKET_BOARD_PROVISIONED_SYSTEM_UNIT="$TMPDIR_T/reviewed.service"
if BOARD_UNIX_SOCKET="$TMPDIR_T/missing-runtime/ticket-board.sock" run_service "$SOURCE_REPO" "$DEPLOY_ROOT" deploy-restart >"$TMPDIR_T/socket-verify.out" 2>"$TMPDIR_T/socket-verify.err"; then
    echo "FAIL: deploy-restart should exit nonzero after rolling back failed socket verification" >&2
    exit 1
fi
unset TICKET_BOARD_SKIP_POST_DEPLOY_SOCKET_VERIFY TICKET_BOARD_PROVISIONED_SYSTEM_UNIT
grep -q 'post-deploy socket verification failed: missing runtime directory' "$TMPDIR_T/socket-verify.err" || {
    echo "FAIL: socket verification failure was not reported" >&2
    cat "$TMPDIR_T/socket-verify.err" >&2
    exit 1
}
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$new_current" ]] || {
    echo "FAIL: post-deploy socket verification failure did not roll back current" >&2
    exit 1
}
restart_count="$(grep -c 'systemctl:restart pgu-ticket-board.service' "$LOGFILE" || true)"
[[ "$restart_count" == "2" ]] || {
    echo "FAIL: socket verification rollback should restart once for deploy and once after restoring previous release, saw $restart_count" >&2
    cat "$LOGFILE" >&2
    exit 1
}

# SYRD-1095: a deploy-restart run by hand -- no reviewed copy of the unit, no root behind it -- rolls back across a
# changed unit. The board then runs the release `current` names, or the command says it does not and what to run.
export TICKET_BOARD_HEALTH_GATE_SERVED="$TMPDIR_T/served"
fail() {
    echo "FAIL: $1" >&2
    cat "$LOGFILE" "$TMPDIR_T/by-hand.err" >&2
    exit 1
}
new_release() {
    printf '#!/usr/bin/env python3\nprint("%s")\n' "$1" >"$SOURCE_REPO/scripts/ticket-board.py"
    git -C "$SOURCE_REPO" add scripts/ticket-board.py
    git -C "$SOURCE_REPO" commit -m "$1" >/dev/null
}
# A deploy by hand whose first smoke check after the restart fails; its exit status is in `status`.
failing_deploy_by_hand() {
    : >"$LOGFILE"
    touch "$FAIL_ONCE"
    status=0
    TICKET_BOARD_FAIL_LIVE_SMOKE_ONCE="$FAIL_ONCE" run_service "$SOURCE_REPO" "$DEPLOY_ROOT" deploy-restart \
        >"$TMPDIR_T/by-hand.out" 2>"$TMPDIR_T/by-hand.err" || status=$?
}

new_release "unit A"
ship_installed_unit
run_service "$SOURCE_REPO" "$DEPLOY_ROOT" deploy-restart >/dev/null 2>"$TMPDIR_T/by-hand.err" || fail "unit A should deploy"
unit_a="$(readlink -f "$DEPLOY_ROOT/current")"
[[ "$(cat "$TICKET_BOARD_HEALTH_GATE_SERVED")" == "$(basename "$unit_a")" ]] || fail "the board should serve unit A"
new_release "unit B"
BOARD_UNIX_SOCKET="$TMPDIR_T/unit-b/ticket-board.sock" ship_installed_unit
! cmp -s "$SYSTEM_UNIT_PATH" "$unit_a/deploy/systemd/pgu-ticket-board.service.boardsvc" || fail "the unit should have changed"
# Runs a command the output told an operator to run, with `sudo` standing in for root against this test's own files.
cat >"$MOCKDIR/sudo" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
if [[ "$1" == "install" && "$2 $3 $4 $5" == "-o root -g root" ]]; then
    shift 5
    exec install "$@"
fi
exec "$@"
EOF
chmod +x "$MOCKDIR/sudo"
run_printed_command() {
    local command
    command="$(grep -o 'sudo \(install\|sed\|systemctl\) .*sudo systemctl restart pgu-ticket-board.service' "$TMPDIR_T/by-hand.err" | tail -n 1)" || true
    [[ -n "$command" ]] || fail "no command was printed to run"
    PATH="$MOCKDIR:/usr/bin:/bin" TICKET_BOARD_HEALTH_GATE_LOG="$LOGFILE" \
        TICKET_BOARD_HEALTH_GATE_UNIT="$SYSTEM_UNIT_PATH" TICKET_BOARD_HEALTH_GATE_SERVED="$TICKET_BOARD_HEALTH_GATE_SERVED" \
        bash -c "$command" || fail "the printed command failed: $command"
}
own_unit_back="sudo install -o root -g root -m 0644 $unit_a/deploy/systemd/pgu-ticket-board.service.boardsvc $SYSTEM_UNIT_PATH && sudo systemctl daemon-reload && sudo systemctl reset-failed pgu-ticket-board.service && sudo systemctl restart pgu-ticket-board.service"

failing_deploy_by_hand
[[ "$status" == 3 ]] || fail "a rollback by hand across a changed unit should exit 3, not $status"
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$unit_a" ]] || fail "it should put current back on unit A"
[[ "$(cat "$TICKET_BOARD_HEALTH_GATE_SERVED")" == "$(basename "$unit_a")" ]] || fail "the board should serve what current names"
[[ "$(grep -c '^systemctl:restart pgu-ticket-board.service$' "$LOGFILE")" == 2 ]] || fail "it should restart twice"
grep -q "rollback-pass; restored $unit_a after http-smoke failed" "$TMPDIR_T/by-hand.err" || fail "it should say the rollback passed"
grep -qF "$own_unit_back" "$TMPDIR_T/by-hand.err" || fail "it should say how to put unit A's own unit back"
run_printed_command
cmp -s "$SYSTEM_UNIT_PATH" "$unit_a/deploy/systemd/pgu-ticket-board.service.boardsvc" || fail "the printed command should put unit A's unit back"
new_release "unit B again"
cp "$SOURCE_REPO/deploy/systemd/pgu-ticket-board.service.boardsvc" "$SYSTEM_UNIT_PATH"  # unit B's own, as before

export TICKET_BOARD_HEALTH_GATE_FAIL_RESTART=2
failing_deploy_by_hand
unset TICKET_BOARD_HEALTH_GATE_FAIL_RESTART
[[ "$status" == 1 ]] || fail "a rollback whose restart failed should exit 1, not $status"
grep -q 'post-restart-rollback-failed: http-smoke' "$TMPDIR_T/by-hand.err" || fail "it should name the failed rollback"
grep -q 'ERROR: rollback after http-smoke failed: the board could not be restarted' "$TMPDIR_T/by-hand.err" || fail "it should say the board was not restarted"
grep -qF "$own_unit_back" "$TMPDIR_T/by-hand.err" || fail "it should say what to run after a failed restart"
run_printed_command  # the restart is still refused: the command has to get past that
[[ "$(cat "$TICKET_BOARD_HEALTH_GATE_SERVED")" == "$(basename "$unit_a")" ]] || fail "after the printed command the board should serve unit A"
cp "$SOURCE_REPO/deploy/systemd/pgu-ticket-board.service.boardsvc" "$SYSTEM_UNIT_PATH"

# A board that answers /api/build and cannot reach its database is not a rollback that passed.
new_release "no database"
export TICKET_BOARD_FAIL_LIVE_DATABASE=1
failing_deploy_by_hand
unset TICKET_BOARD_FAIL_LIVE_DATABASE
[[ "$status" == 1 ]] || fail "a rollback to a board that cannot read its database should exit 1, not $status"
if grep -q 'rollback-pass' "$TMPDIR_T/by-hand.err"; then fail "it should not say that rollback passed"; fi
grep -q 'did not pass its smoke check' "$TMPDIR_T/by-hand.err" || fail "it should say the smoke check did not pass"

# A unit that names its release directly, as root's exact-release units do: no restart can bring the previous code back.
# `current` has moved back by then, so the command printed has to work in that state: it is run here.
new_release "pinned previous"
run_service "$SOURCE_REPO" "$DEPLOY_ROOT" deploy-restart >/dev/null 2>"$TMPDIR_T/by-hand.err" || fail "the previous release should deploy"
previous="$(readlink -f "$DEPLOY_ROOT/current")"
sed "s|$DEPLOY_ROOT/current|$previous|g" "$SYSTEM_UNIT_PATH" >"$TMPDIR_T/pinned-previous.service"
new_release "pinned unit"
pinned="$DEPLOY_ROOT/releases/$(git -C "$SOURCE_REPO" rev-parse HEAD)"
sed "s|$previous|$pinned|g" "$TMPDIR_T/pinned-previous.service" >"$SYSTEM_UNIT_PATH"
cp "$SYSTEM_UNIT_PATH" "$TMPDIR_T/reviewed.service"
export TICKET_BOARD_PROVISIONED_SYSTEM_UNIT="$TMPDIR_T/reviewed.service"
failing_deploy_by_hand
unset TICKET_BOARD_PROVISIONED_SYSTEM_UNIT
[[ "$(cat "$TICKET_BOARD_HEALTH_GATE_SERVED")" == "$(basename "$pinned")" ]] || fail "the board should still serve the pinned release"
[[ "$status" == 1 ]] || fail "a rollback the board does not follow should exit 1, not $status"
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$previous" ]] || fail "current should name the previous release"
if grep -q 'rollback-pass' "$TMPDIR_T/by-hand.err"; then fail "it should not say the rollback passed"; fi
grep -q "the board was restarted but does not serve $(basename "$previous")" "$TMPDIR_T/by-hand.err" || fail "it should say the board does not serve the previous release"
if grep -q 'rollback-release' "$TMPDIR_T/by-hand.err"; then fail "rollback-release refuses a tenant whose current already names the release"; fi
run_printed_command
[[ "$(cat "$TICKET_BOARD_HEALTH_GATE_SERVED")" == "$(basename "$previous")" ]] || fail "after the printed command the board should serve the previous release"
cmp -s "$SYSTEM_UNIT_PATH" "$TMPDIR_T/pinned-previous.service" || fail "the printed command should leave the unit as it was before the deploy"

echo "ticket_board_service_health_gate_test: ok"
