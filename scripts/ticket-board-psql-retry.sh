# A sourced library (ticket-board-migrate, ticket-board-service.sh and ticket-board-notify-listener-service.sh),
# not a command.
#
# SYRD-1242: a migration and the running board can take the same two tables in opposite orders. PostgreSQL breaks
# the deadlock by ending one of them, and when that is the migration the deploy failed. A transaction it ends
# leaves nothing behind, so SQL that is one transaction can simply be applied again. Any other error stops at once.
# database_admin.py holds the same rule for the rbac.sql that root applies.

readonly DEADLOCK_ATTEMPTS=5
# The error is matched by its words, so ask the server for English; left alone where the role may not set it.
readonly DEADLOCK_IN_ENGLISH="DO \$\$ BEGIN SET lc_messages = 'C'; EXCEPTION WHEN insufficient_privilege THEN NULL; END \$\$;"

# Whether the SQL on stdin is one transaction, so none of it stays when it fails: BEGIN; first, COMMIT; last, and
# nothing else that begins or ends one, or that psql runs itself. A function body says BEGIN and END too, so what
# is inside quotes ($tag$ or ') and comments is not read. Anything less plain is not retried.
one_transaction() {
    awk '
        # A statement, with its ending: "commit text," is a column of a table.
        BEGIN {
            statement = "((BEGIN|COMMIT|END|ROLLBACK|ABORT)([ \t]+(WORK|TRANSACTION))?([ \t]+AND([ \t]+NO)?[ \t]+CHAIN)?" \
                "[ \t]*(;|$)|(START|PREPARE)[ \t]+TRANSACTION)"
        }
        {
            code = ""; rest = $0
            while (rest != "") {
                if (body != "") {
                    at = index(rest, body)
                    if (!at) break
                    rest = substr(rest, at + length(body)); body = ""
                    continue
                }
                # \047 is the single quote. Whichever opens first hides the others.
                if (!match(rest, /--|\/\*|\047|\$([A-Za-z_][A-Za-z_0-9]*)?\$/)) { code = code rest; break }
                token = substr(rest, RSTART, RLENGTH); code = code substr(rest, 1, RSTART - 1)
                if (token == "--") break
                body = (token == "/*") ? "*/" : token; rest = substr(rest, RSTART + RLENGTH)
            }
            line = toupper(code); gsub(/^[ \t\r]+|[ \t\r]+$/, "", line)
        }
        line == "" { next }
        { if (first == "") first = line; last = line }
        line ~ ("^" statement) { marks++ }
        line ~ (";[ \t]*" statement) { other = 1 }
        line ~ /^\\/ { other = 1 }
        END { exit !(first == "BEGIN;" && last == "COMMIT;" && marks == 2 && !other) }
    '
}

# apply_rbac_file <database url> <file>: rbac.sql, which is one transaction, with psql's own status and output.
apply_rbac_file() {
    retry_on_deadlock "$(basename "$2")" psql -X -v ON_ERROR_STOP=1 "$1" -c "$DEADLOCK_IN_ENGLISH" -f "$2"
}

# retry_on_deadlock <label> <command...>: the command applies one transaction and returns psql's status. Its stdout
# is untouched and its stderr is passed on when it ends. The retry is reported on fd DEADLOCK_LOG_FD (stderr).
retry_on_deadlock() {
    local label="$1" attempt errors status
    shift
    for ((attempt = 1; ; attempt++)); do
        { errors="$("$@" 2>&1 1>&3 3>&-)" && status=0 || status=$?; } 3>&1
        [[ -z "$errors" ]] || printf '%s\n' "$errors" >&2
        if [[ "$status" == 0 || "$attempt" -ge "$DEADLOCK_ATTEMPTS" || "$errors" != *"ERROR:  deadlock detected"* ]]; then
            return "$status"
        fi
        printf '[ticket-board] %s lost a deadlock to the running board (attempt %d of %d); nothing of it was kept, trying it again\n' \
            "$label" "$attempt" "$DEADLOCK_ATTEMPTS" >&"${DEADLOCK_LOG_FD:-2}"
        sleep 1
    done
}
