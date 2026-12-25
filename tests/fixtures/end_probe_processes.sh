# end_processes_with <NAME=value>...: kill every process whose environment has one of them, and see them all gone.
# A probe's real CLI writes into the run's home for as long as it takes to hang up, and the caller deletes that home
# as soon as the probe returns (SYRD-1144). Name only entries the probe gave its own run and does not have itself.
end_processes_with() {
    local p entry left want=()
    for entry in "$@"; do want+=(-e "$entry"); done
    while left=$(for p in /proc/[0-9]*; do
            tr '\0' '\n' 2>/dev/null < "$p/environ" | grep -qxF "${want[@]}" && echo "${p#/proc/}"
        done); [ -n "$left" ]; do
        kill -KILL $left 2>/dev/null
        sleep 0.05
    done
}
