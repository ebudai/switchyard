# Sourced by ticket-board-service.sh; not a program of its own.
#
# The end of a deploy-restart's rollback when it was run by hand (SYRD-1095). `rollback_live_service`, in the service
# script, names the failed check and puts `current` back; this restarts the board, proves which release it then serves,
# and otherwise says what to run. It reads the service script's configuration and helpers when it is called, as
# ticket-board-service-health.sh does.

# Root's deploy-release names its trusted release, and after a rollback here it puts the previous units back and
# restarts the board itself (tenant_release_deploy.restore_units). A deploy-restart run by hand has nobody after it.
root_finishes_this_rollback() {
    [[ -n "${TICKET_BOARD_TRUSTED_RELEASE_DIR:-}" ]]
}

# The previous release's own unit, when it ships one that is not the installed one; status 1 otherwise.
previous_unit_not_installed() {
    local scope="$1" previous_release="$2" installed_unit previous_unit
    [[ "$scope" == "system" && -z "$PROVISIONED_SYSTEM_UNIT" ]] || return 1
    installed_unit="$(system_unit_file_path)" || return 1
    previous_unit="$(system_unit_candidate_path_for_release "$previous_release")" || return 1
    ! cmp -s "$previous_unit" "$installed_unit" || return 1
    printf '%s\n' "$previous_unit"
}

# The release directory the installed unit runs its board from, when it does not run it through `current`.
installed_unit_release() {
    sed -n 's|^ExecStart=.* \([^ ]*\)/scripts/ticket-board\.py\( .*\)\{0,1\}$|\1|p' "$1" | head -n 1
}

# Loads the unit as it now is and restarts the board. `reset-failed` first: a board systemd has stopped starting
# ("start of the service was attempted too often") would otherwise refuse the restart.
operator_restart_command() {
    printf 'sudo systemctl daemon-reload && sudo systemctl reset-failed %s && sudo systemctl restart %s' "$SERVICE_NAME" "$SERVICE_NAME"
}

# What to run when a rollback by hand did not put the board on the release `current` names. Every command here has to
# work in that state: `rollback-release` refuses a tenant whose `current` already names that release, and this script's
# own `restart` refuses a unit the release does not ship.
rollback_by_hand_remedy() {
    local scope="$1" previous_release="$2" previous_sha="$3" installed_unit previous_unit named="" wanted command
    installed_unit="$(system_unit_file_path || true)"
    if previous_unit="$(previous_unit_not_installed "$scope" "$previous_release")"; then
        printf 'Ask an operator to put its own unit back and restart it: sudo install -o root -g root -m 0644 %s %s && %s' \
            "$previous_unit" "$installed_unit" "$(operator_restart_command)"
        return
    fi
    if [[ "$scope" != "system" ]]; then
        printf 'Run: systemctl --user reset-failed %s && systemctl --user restart %s' "$SERVICE_NAME" "$SERVICE_NAME"
        return
    fi
    if [[ -n "$installed_unit" ]] && ! grep -qF -- "$BOARD_CURRENT_LINK/" "$installed_unit"; then
        named="$(installed_unit_release "$installed_unit")"
    fi
    wanted="${named%/*}/$previous_sha"
    if [[ -z "$named" || "$named" == "$wanted" ]]; then
        printf 'Ask an operator to run: %s' "$(operator_restart_command)"
        return
    fi
    command="sudo sed -i 's|$named|$wanted|g' $installed_unit && $(operator_restart_command)"
    if [[ -f "$wanted/scripts/ticket-board.py" ]]; then
        printf 'The installed unit runs %s. Ask an operator to point it back and restart it: %s' "$named" "$command"
    else
        printf 'The installed unit runs %s and there is no release at %s. Ask an operator to install that release there, then run: %s' \
            "$named" "$wanted" "$command"
    fi
}

# SYRD-1095: a rollback by hand ends with the board running the release `current` names, or says that it does not and
# what to run. The restart runs in a subshell, so a step of it that dies is still reported here.
finish_rollback_by_hand() {
    local scope="$1" previous_release="$2" check="$3" previous_sha previous_unit trouble="" status=0
    previous_sha="$(basename "$previous_release")"
    [[ ! -f "$previous_release/.pgu-deploy-sha" ]] || previous_sha="$(<"$previous_release/.pgu-deploy-sha")"
    set +e
    (set -e; restart_live_service "$scope" "$previous_release")
    status=$?
    set -e
    if (( status != 0 )); then
        trouble="the board could not be restarted, so it may still run the release that failed"
    elif ! smoke_check_http; then
        trouble="$previous_release did not pass its smoke check"
    elif ! verify_live_build_id "$previous_sha"; then
        trouble="the board was restarted but does not serve $previous_sha"
    fi
    if [[ -n "$trouble" ]]; then
        log "post-restart-rollback-failed: $check"
        die "rollback after $check failed: $trouble. $BOARD_CURRENT_LINK names $previous_release. $(rollback_by_hand_remedy "$scope" "$previous_release" "$previous_sha")"
    fi
    if previous_unit="$(previous_unit_not_installed "$scope" "$previous_release")"; then
        log "the board serves $previous_sha under the installed unit, which is not the one that release ships ($previous_unit). $(rollback_by_hand_remedy "$scope" "$previous_release" "$previous_sha")"
    fi
}
