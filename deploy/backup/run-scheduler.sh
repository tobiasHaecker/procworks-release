#!/bin/sh
# SPDX-License-Identifier: BUSL-1.1
# Lightweight in-container scheduler for the Compose `backup` service.
#
# Runs backup-once.sh on a schedule without pulling in a cron package (the
# postgres:16-alpine image ships none). Also honours an on-demand trigger file
# so an optional "back up now" GUI action (roadmap B6) can request an immediate
# run by touching a marker -- the API never runs pg_dump itself (no coupling,
# no DB credentials in the API container).
#
# BACKUP_CRON: a reduced 5-field expression "MIN HOUR * * *".
#   * MIN and HOUR accept an integer or "*" (every minute / every hour).
#   * The day-of-month, month and day-of-week fields must be "*" (documented
#     limitation -- daily/hourly cadence covers the target deployments).
#   * What cannot be used is named in the log by its field, never by what is
#     entered: a value in the wrong line of the settings may be anything. Without
#     a usable MIN and HOUR the service runs on for backups on demand only.
# Default "0 2 * * *" = daily at 02:00 UTC.
set -eu

_dir="$(cd "$(dirname "$0")" && pwd)"
_no_database=1  # each backup run reads the address of the database itself
. "${_dir}/lib.sh"

BACKUP_CRON="${BACKUP_CRON:-0 2 * * *}"
_run_now_marker="${BACKUP_DIR}/.run-now"

# Parse the (reduced) cron expression once at startup.
_min="$(printf '%s' "$BACKUP_CRON"  | awk '{print $1}')"
_hour="$(printf '%s' "$BACKUP_CRON" | awk '{print $2}')"
_dom="$(printf '%s' "$BACKUP_CRON"  | awk '{print $3}')"
_mon="$(printf '%s' "$BACKUP_CRON"  | awk '{print $4}')"
_dow="$(printf '%s' "$BACKUP_CRON"  | awk '{print $5}')"

# is_time VALUE LAST -> true if VALUE is "*" or a whole number from 0 to LAST, so
# that the time it stands for comes at all.
is_time() {
    case "$1" in
        "*") return 0 ;;
        ""|*[!0-9]*|?????*) return 1 ;;
    esac
    [ "$1" -le "$2" ]
}

_schedule="none"
if is_time "$_min" 59 && is_time "$_hour" 23; then
    _schedule="$_min $_hour * * *"
    if [ "$_dom" != "*" ] || [ "$_mon" != "*" ] || [ "$_dow" != "*" ]; then
        log warn scheduler "BACKUP_CRON: only 'MIN HOUR * * *' is supported; the fields for day, month and weekday are ignored"
    fi
else
    log error scheduler "BACKUP_CRON: MIN has to be * or 0 to 59, HOUR * or 0 to 23 -- no scheduled backup is made until this is corrected"
fi

# Prepare the shared control surface (roadmap B6): the API writes .run-now here
# and reads backups-index.json. The directory is writable across container
# users, but a file in it belongs to its writer (see prepare_control_dir in
# lib.sh). It holds only metadata + a trigger marker -- never dumps.
if [ -n "$BACKUP_CONTROL_DIR" ]; then
    prepare_control_dir
    publish_index                 # so pre-existing backups show up immediately
fi

log info scheduler "started; schedule='$_schedule' dir='$BACKUP_DIR'"
check_alerting
check_retention || log error scheduler "no old backup will be deleted: $_keep_problem"

# field_matches PATTERN CURRENT -> true if PATTERN is "*" or equals CURRENT
# (with leading zeros stripped so "02" matches hour 2).
field_matches() {
    [ "$1" = "*" ] && return 0
    _p="$(printf '%s' "$1" | sed 's/^0*//')"; _p="${_p:-0}"
    _c="$(printf '%s' "$2" | sed 's/^0*//')"; _c="${_c:-0}"
    [ "$_p" = "$_c" ]
}

# A file a run writes to when all its work is done and it only reports any more
# (see reports_now in backup-once.sh). Without room for it the service waits for
# the end of a run in any case.
_report_note="$(mktemp 2>/dev/null)" || _report_note=""

# stop_scheduler STATUS -> reaction to SIGINT/SIGTERM (container stop, update).
# Passes the signal on to a running backup and waits for it, so that the run
# removes its unfinished files and reports itself as interrupted, then ends.
#   * The work of a run is waited for without a limit of our own. How long that
#     can be is decided by the stop timeout of the container (Docker: 10 seconds
#     unless set otherwise), after which everything ends the hard way. A run that
#     has not ended after 8 seconds is therefore named in the log while there is
#     still time to. What it leaves behind then is never taken for a backup.
#   * Its report is waited for no longer than 8 seconds: an alert target that
#     does not answer holds up no stop.
# What is stopped is the last program started, a backup run or the pause of the
# loop: `$!` names it from the moment it runs. One that has ended is not there any
# more, and nothing is waited for.
stop_scheduler() {
    trap '' INT TERM
    set +u                                        # nothing may have been started yet
    _child="$!"
    if [ -n "$_child" ]; then
        kill -TERM "$_child" 2>/dev/null || true
        _began="$(date -u +%s)"; _reports=""; _told=""
        while kill -0 "$_child" 2>/dev/null; do
            _at="$(date -u +%s)"
            if [ -z "$_reports" ] && [ -n "$_report_note" ] && [ -s "$_report_note" ]; then
                _reports="$_at"
            fi
            if [ -n "$_reports" ] && [ $(( _at - _reports )) -ge 8 ]; then
                log warn scheduler "the run waits for its alert target, it is ended without its report"
                kill -KILL "$_child" 2>/dev/null || true
                break
            fi
            if [ -z "$_told" ] && [ $(( _at - _began )) -ge 8 ]; then
                _told=1
                log warn scheduler "the run did not end within 8 seconds, still waiting for it"
            fi
            sleep 0.2 2>/dev/null || sleep 1      # not every sleep knows fractions
        done
        wait "$_child" 2>/dev/null || true
    fi
    [ -z "$_report_note" ] || rm -f "$_report_note"
    log info scheduler "stopped"
    exit "$1"
}
trap 'stop_scheduler 130' INT
trap 'stop_scheduler 143' TERM

# in_child COMMAND... -> runs COMMAND as a child process and waits for it; a
# signal is then handled at once and not only when COMMAND has ended. Returns
# the exit status of COMMAND.
in_child() {
    if [ -n "$_report_note" ]; then : > "$_report_note"; fi
    BACKUP_REPORT_NOTE="$_report_note" "$@" &
    _rc=0
    wait "$!" || _rc=$?
    return "$_rc"
}

# due_since MINUTE -> true if the schedule asks for a run in MINUTE (minutes
# since 1970, UTC) or a later one up to now. Sets _now to the current minute.
due_since() {
    _now=$(( $(date -u +%s) / 60 ))
    _m="$1"
    while [ "$_m" -le "$_now" ]; do
        if field_matches "$_hour" "$(( _m / 60 % 24 ))" && field_matches "$_min" "$(( _m % 60 ))"; then
            return 0
        fi
        _m=$(( _m + 1 ))
    done
    return 1
}

_last_run=0             # minute of the last look that led to a scheduled run

while true; do
    # The minute this look at the schedule starts from. A backup on demand may
    # run past the time of the daily one, which is then made right after it.
    _from=$(( $(date -u +%s) / 60 ))
    [ "$_from" -gt "$_last_run" ] || _from=$(( _last_run + 1 ))

    # On-demand run requested by an operator (marker in the backup dir) or by the
    # admin GUI (marker in the shared control dir): consume it and run now.
    _triggered=""
    [ -f "$_run_now_marker" ] && _triggered="$_run_now_marker"
    if [ -n "$BACKUP_CONTROL_DIR" ] && [ -f "${BACKUP_CONTROL_DIR}/.run-now" ]; then
        _triggered="${BACKUP_CONTROL_DIR}/.run-now"
    fi
    if [ -n "$_triggered" ]; then
        rm -f "$_run_now_marker" "${BACKUP_CONTROL_DIR:-/nonexistent}/.run-now" 2>/dev/null || true
        log info scheduler "on-demand trigger received ($_triggered)"
        in_child "${_dir}/backup-once.sh" on-demand || log error scheduler "on-demand backup failed"
    fi

    if due_since "$_from"; then
        _last_run="$_now"
        log info scheduler "scheduled run"
        in_child "${_dir}/backup-once.sh" || log error scheduler "scheduled backup failed"
    fi

    # Check roughly twice per minute so we never miss the matching minute.
    in_child sleep 30
done
