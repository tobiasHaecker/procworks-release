#!/bin/sh
# SPDX-License-Identifier: BUSL-1.1
# Produce ONE consistent ProcWorks backup, write its manifest, optionally
# encrypt and sync it off-site, then apply GFS retention.
#
# Consistency comes from the method, not from a follow-up check: pg_dump reads
# the whole database in a single MVCC snapshot (--serializable-deferrable), so
# every table is captured at the same logical instant even while the API keeps
# writing: a request in flight is in the dump completely or not at all.
#
# Promises, however the run ends (success, failed step, full disk, missing
# program, SIGINT/SIGTERM):
#   * With BACKUP_PASSPHRASE set there is never a readable backup in BACKUP_DIR
#     (nor anywhere else on a disk) -- see dump_encrypted in lib.sh.
#   * A backup is a dump together with its manifest. It appears under its name
#     only when both are complete; until then there are hidden ".partial" files.
#     A dump without a manifest is no backup for any of these scripts, and none
#     of them deletes it; each run names it in the log (see lone_dump in lib.sh).
#   * A run that fails exits non-zero, logs why and reports it to
#     BACKUP_ALERT_WEBHOOK.
#   * A backup that is complete stays, and no signal turns it into a failed one:
#     one that comes while the success is being reported changes nothing.
#   * Nothing is reported as "ok" whose off-site copy or retention did not run. A
#     retention setting that cannot be read deletes no backup; the run says so
#     before the dump and reports it. Such a run still ends with 0: the backup is
#     there.
# After SIGKILL nothing can run any more. Whenever it comes, the newest backup is a
# complete one: what is left then are at most ".partial" files (encrypted, if a
# passphrase is set), which a later run removes, or a manifest without a dump,
# which counts for nothing.
#
# Usage: backup-once.sh [on-demand]    (invoked by run-scheduler.sh or manually)
#        on-demand marks the backup as an extra one: it has a small retention of
#        its own and never takes the place of a daily one (see prune in lib.sh).
# Env:   see lib.sh for all knobs (BACKUP_DIR, BACKUP_KEEP_*, BACKUP_PASSPHRASE,
#        BACKUP_SYNC_CMD, BACKUP_ALERT_WEBHOOK, PROCWORKS_VERSION) and libpq
#        variables (PGHOST/PGUSER/PGPASSWORD/PGDATABASE). BACKUP_REPORT_NOTE is no
#        setting: run-scheduler.sh names a file with it (see reports_now).
set -eu

_dir="$(cd "$(dirname "$0")" && pwd)"

# Backups contain sensitive business data -> owner-only files/dirs.
umask 077

_on_demand=false
[ "${1:-}" != on-demand ] || _on_demand=true

_part=""        # the backup while it is being written
_part_of=""     # its manifest while it is being written
_open=""        # 1 while the two get their names
_written=""     # 1 from the moment the backup and its manifest are there
_work=""        # private folder for the encryption (named pipe, home of gpg)
_dump_pid=""    # running pg_dump
_gpg_pid=""     # running gpg
_phase=fatal    # what a failed run reports: the step ...
_reason="backup failed, see the messages before this one"       # ... and why
_died=""        # set by `die` in lib.sh: the reason, already in the log
_loaded=""      # 1 when lib.sh has been read completely
_report_note="${BACKUP_REPORT_NOTE:-}"
unset BACKUP_REPORT_NOTE

# fail PHASE MESSAGE -> ends the run as failed; on_exit cleans up and reports.
fail() {
    _phase="$1"; _reason="$2"
    exit 1
}

# reports_now -> tells the service that this run has done all its work, including
# the cleaning up, and from here on only reports it. The service waits for the
# work of a run, but not for long for an alert target (see stop_scheduler in
# run-scheduler.sh). Without a note, or without room for it, nothing happens.
reports_now() {
    [ -z "$_report_note" ] || { echo reports > "$_report_note"; } 2>/dev/null || true
}

# interrupted STATUS -> reaction to SIGINT (130) and SIGTERM (143). Says whether
# there is a backup of this run: there is one as soon as the dump has its name,
# the last of the two to get it.
interrupted() {
    if [ -n "$_open" ] && [ ! -e "$_part" ]; then _open=""; _written=1; fi
    _phase=fatal; _reason="backup interrupted by a signal"
    [ -z "$_written" ] || _reason="stopped by a signal after the backup was written, the off-site copy or the retention may be incomplete"
    exit "$1"
}

# on_exit STATUS -> runs whenever the script ends. Stops what still runs and
# removes everything unfinished; only then reports a failure (log and alert),
# because the alert may take its time. That includes a failure nobody foresaw
# (a failed command under set -e, e.g. on a full disk). Keeps STATUS as the
# exit status -- except when lib.sh could not be read to its end, which some shells
# call a success.
on_exit() {
    set +e
    if [ -z "$_loaded" ] && [ "$1" -eq 0 ]; then set -- 1; fi
    trap '' INT TERM
    for _pid in $_dump_pid $_gpg_pid; do kill "$_pid" 2>/dev/null; done
    for _pid in $_dump_pid $_gpg_pid; do wait "$_pid" 2>/dev/null; done
    if [ -n "$_part" ]; then rm -f "$_part"; fi
    if [ -n "$_part_of" ]; then rm -f "$_part_of"; fi
    if [ -n "$_open" ]; then rm -f "${_stem}.manifest.json"; fi
    if [ -n "$_work" ]; then rm -rf "$_work"; fi
    reports_now
    if [ "$1" -ne 0 ]; then
        [ -n "$_died" ] || log error "$_phase" "$_reason"
        alert error "${_died:-$_reason}"
    fi
    exit "$1"
}

trap 'on_exit $?' EXIT
trap 'interrupted 130' INT
trap 'interrupted 143' TERM

# Only now: reading the settings can already end the run (see `die`), and that
# is reported like every other failure. The one thing that cannot be reported is
# a missing or unusable lib.sh: the program for the alert stands in there, and the
# log line comes from the stand-ins here, which lib.sh replaces.
log() { printf 'ts=%s level=%s phase=%s msg="%s"\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" "$3"; }
alert() { :; }
_run_reason="$_reason"
_reason="lib.sh next to this script is missing or cannot be used: no backup is made, and nobody is alerted"
[ -r "${_dir}/lib.sh" ] && [ -s "${_dir}/lib.sh" ] || exit 1
. "${_dir}/lib.sh"
_loaded=1; _reason="$_run_reason"

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR" 2>/dev/null || true

remove_leftovers              # of a run that was ended the hard way
name_lone_dumps

# Timestamped, minute-precision name matching the documented pattern
# (procworks-YYYY-MM-DDTHH-MM.dump). UTC keeps names monotonic across DST.
_ts="$(date -u +%Y-%m-%dT%H-%M)"
_stem="${BACKUP_DIR}/${BACKUP_PREFIX}-${_ts}"
_encrypted=false
_dump="${_stem}.dump"
_other="${_dump}.gpg"

# The backup of the schedule from this very minute is about to be replaced: the
# new one then stands in for it, whatever asked for it.
if [ "$_on_demand" = true ]; then
    for _same in "$_dump" "$_other"; do
        [ -f "$_same" ] && has_manifest "$(basename "$_same")" || continue
        is_on_demand "$(basename "$_same")" || _on_demand=false
    done
fi

if [ -n "$BACKUP_PASSPHRASE" ]; then
    # What the encryption needs is checked before the database is read at all.
    _encrypted=true
    _dump="${_stem}.dump.gpg"
    _other="${_stem}.dump"
    command -v gpg >/dev/null 2>&1 || fail encrypt \
        "BACKUP_PASSPHRASE is set but gpg is not installed -- use the image built from deploy/backup/Dockerfile; no backup was written"
    _work="$(mktemp -d)" || fail encrypt "no temporary folder for the encryption; no backup was written"
elif encryption_dropped; then
    log warn encrypt "this backup is NOT encrypted, earlier ones are: BACKUP_PASSPHRASE is not set"
fi

# A dump without a manifest is never written over (see lone_dump).
if [ -f "$_dump" ] && ! has_manifest "$(basename "$_dump")"; then
    fail dump "$(basename "$_dump") is there without a usable manifest and is not replaced; no backup was written, the next minute has a free name"
fi

# A setting nobody can read is named now; prune deletes nothing with it.
check_retention || log error prune "this run deletes no old backup: $_keep_problem"

log info dump "starting consistent dump -> $(basename "$_dump")"

# -Fc: custom format (compressed, selectively restorable).
# --serializable-deferrable: wait for a snapshot that cannot see a serialization
# anomaly, without blocking concurrent writers (maximum-strictness online dump).
# In the background, so that a signal is handled at once and not only when the
# dump has ended.
_part="${BACKUP_DIR}/.${BACKUP_PREFIX}-${_ts}.$$.partial"
_status=0
if [ "$_encrypted" = true ]; then
    dump_encrypted "$_part" "$_work" || _status=$?
    [ "$_status" -ne 1 ] || fail encrypt "encryption failed; no backup was written"
else
    pg_dump -Fc --serializable-deferrable --file "$_part" &
    _dump_pid=$!
    wait "$_dump_pid" || _status=2
    _dump_pid=""
fi
[ "$_status" -eq 0 ] || fail dump "pg_dump failed"

log info dump "dump complete ($(wc -c < "$_part" | tr -d ' ') bytes, encrypted=${_encrypted})"

# Manifest (checksum, versions, Alembic head, rough row counts) for later verify.
_part_of="${_part%.partial}.manifest.partial"
write_manifest "$_part" "$(basename "$_dump")" "$_part_of" "$_encrypted" "$_on_demand"

# Both complete: give them their names, the dump last. A backup of the same minute
# is replaced, also when only one of the two is encrypted -- both share one
# manifest. It goes first, the dump before its manifest, so that at no moment a
# dump stands next to the manifest of another one.
if has_manifest "$(basename "$_other")"; then rm -f "$_other"; fi
rm -f "$_dump"
rm -f "${_stem}.manifest.json"
_open=1
mv -f "$_part_of" "${_stem}.manifest.json"
mv -f "$_part" "$_dump"
_written=1
_part=""; _part_of=""; _open=""
_reason="backup ${_ts} was written, but a step after it failed, see the messages before this one"
log info manifest "wrote $(basename "$_stem").manifest.json"

# Off-site copy (optional) and retention. Their failure does not undo the backup --
# it counts as made, but the run is not reported as "ok".
_synced=1
sync_offsite || _synced=0     # has already reported itself
_pruned=1
prune || _pruned=0            # has named the reason in the log

# The work is done: from here on a signal changes nothing any more.
trap '' INT TERM
mark_success
publish_index                 # refresh the API-readable metadata index (roadmap B6)
if [ "$_synced$_pruned" = 11 ]; then
    log info done "backup ${_ts} finished successfully"
else
    log warn done "backup ${_ts} was written, but not every step after it succeeded"
fi
# Last, because the alert may take its time. Never a success message after an error
# message of the same run: a monitor that keeps the last status would show "ok".
reports_now
if [ "$_pruned" -eq 0 ]; then
    alert error "backup ${_ts} was written, but old backups were not deleted${_keep_problem:+: $_keep_problem}"
elif [ "$_synced" -eq 1 ]; then
    alert ok "backup ${_ts} succeeded"
fi
