# SPDX-License-Identifier: BUSL-1.1
# Shared helper library for the ProcWorks backup/restore scripts.
#
# Sourced by backup-once.sh, run-scheduler.sh, restore.sh and verify.sh. All
# functions are written for POSIX /bin/sh (busybox ash in postgres:16-alpine) --
# no bashisms (no arrays, no [[ ]]). Database access uses libpq environment
# variables (PGHOST/PGUSER/PGPASSWORD/PGDATABASE) that the container provides.
#
# Design notes:
#   * The backup container only ever talks to PostgreSQL over the network. It
#     never controls other containers and never needs Alembic -- the API
#     container applies migrations on its own start (see docker-entrypoint.sh).
#   * Consistency is a property of the *method*: pg_dump reads one MVCC snapshot,
#     pg_restore replays in one transaction.

# --------------------------------------------------------------------------
# Configuration with sensible, out-of-the-box defaults (all overridable via env).
# --------------------------------------------------------------------------
BACKUP_DIR="${BACKUP_DIR:-/backups}"
BACKUP_PREFIX="${BACKUP_PREFIX:-procworks}"
# How many backups to keep, whole numbers; 0 switches a rule off (see prune).
BACKUP_KEEP_DAILY="${BACKUP_KEEP_DAILY:-14}"
BACKUP_KEEP_WEEKLY="${BACKUP_KEEP_WEEKLY:-8}"
BACKUP_KEEP_MONTHLY="${BACKUP_KEEP_MONTHLY:-6}"
# Optional: symmetric encryption at rest (gpg). With a passphrase set, no
# readable backup is ever written to BACKUP_DIR; when the encryption cannot
# work, backup-once.sh fails and says why.
BACKUP_PASSPHRASE="${BACKUP_PASSPHRASE:-}"
# Optional: off-site copy hook and operational alert webhook.
BACKUP_SYNC_CMD="${BACKUP_SYNC_CMD:-}"
BACKUP_ALERT_WEBHOOK="${BACKUP_ALERT_WEBHOOK:-}"
# Optional: shared "control" directory the API may read (roadmap B6). The
# scheduler publishes a metadata-only index here and watches it for the
# .run-now trigger. It NEVER contains dumps -- the API must not access the dump
# volume. Empty = the read-only admin view is not wired.
BACKUP_CONTROL_DIR="${BACKUP_CONTROL_DIR:-}"
# Optional: best-effort application version recorded in the manifest. The real
# compatibility gate is the Alembic head (read from the database itself).
PROCWORKS_VERSION="${PROCWORKS_VERSION:-unknown}"

# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------

# log LEVEL PHASE MESSAGE...
# Emit one structured, greppable line to stdout, e.g.
#   ts=2026-07-08T02:00:01Z level=info phase=dump msg="starting"
# Structured logging keeps `docker compose logs backup` machine-readable.
log() {
    _level="$1"; _phase="$2"; shift 2
    printf 'ts=%s level=%s phase=%s msg="%s"\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$_level" "$_phase" "$*"
}

# die MESSAGE...
# Log an error and abort the current script with a non-zero exit code. Never
# call a function that may die inside a command substitution: it would end only
# the subshell, and the reason would land in the variable instead of the log.
# The reason stays in _died for the exit handler of the script (backup-once.sh
# reports it), so MESSAGE never contains a secret.
die() {
    log error fatal "$*"
    _died="$*"
    exit 1
}

# --------------------------------------------------------------------------
# Checksums
# --------------------------------------------------------------------------

# checksum FILE -> prints the lowercase sha256 hex digest of FILE.
# Uses busybox `sha256sum` (present in the postgres:16-alpine image).
checksum() {
    sha256sum "$1" | cut -d' ' -f1
}

# is_checksum VALUE -> true for a SHA-256 checksum as sha256sum writes it: 64 digits.
# write_manifest writes nothing else, and has_manifest accepts nothing else.
is_checksum() {
    case "$1" in *[!0123456789abcdef]*) return 1 ;; esac
    [ "${#1}" -eq 64 ]
}

# --------------------------------------------------------------------------
# Restore without login sessions
# --------------------------------------------------------------------------

# restore_list_without_sessions DUMP -> prints the table of contents of DUMP
# (`pg_restore --list`) without the DATA entry of table auth_session.
# Login sessions live in the database and so in every backup. Replayed with
# this list, a restore recreates auth_session EMPTY (its TABLE and CONSTRAINT
# entries stay) inside the same single transaction: every session of the
# backup time ends -- also one that was logged out, or whose login was
# deleted, after the backup -- and everybody logs in again. Only the exact
# table name matches (auth_session_archive would keep its data).
# Fails (status of pg_restore) when the dump cannot be read; an empty list
# would otherwise make pg_restore restore nothing and still succeed.
restore_list_without_sessions() {
    _toc="$(pg_restore --list "$1")" || return 1
    printf '%s\n' "$_toc" | grep -v -E ' TABLE DATA [^ ]+ auth_session( |$)' || true
}

# --------------------------------------------------------------------------
# Connection: derive libpq env from a SQLAlchemy-style DATABASE_URL
# --------------------------------------------------------------------------

# pct_decode STRING -> sets _pct to STRING with every %XX (two hex digits)
# replaced by that byte. A "%" that is not followed by two hex digits stays as
# it is -- the way the API server reads the same URL. The result is handed
# back in a variable, not printed: a command substitution would drop a
# trailing newline of the value.
# Returns 1 for %00 (no variable can hold a NUL byte); _pct is empty then.
pct_decode() {
    _pd_in="$1"
    _pct=""
    while :; do
        case "$_pd_in" in
            *%*) ;;
            *) break ;;
        esac
        _pct="${_pct}${_pd_in%%\%*}"                   # text before the first %
        _pd_in="${_pd_in#*\%}"                         # ... and after it
        _pd_tail="${_pd_in#??}"
        _pd_hex="${_pd_in%"$_pd_tail"}"                # the next two characters
        case "$_pd_hex" in
            00) _pct=""; return 1 ;;
            [0-9A-Fa-f][0-9A-Fa-f])
                # The byte through its octal escape (the only numeric escape
                # every POSIX printf knows); the "x" keeps a newline alive.
                _pd_chr="$(printf "\\$(printf '%03o' "$((0x$_pd_hex))")x")"
                _pct="${_pct}${_pd_chr%x}"
                _pd_in="$_pd_tail"
                ;;
            *) _pct="${_pct}%" ;;
        esac
    done
    _pct="${_pct}${_pd_in}"
}

# _pg_env_for KEYWORD -> prints the libpq environment variable for a
# connection keyword of the URL's query, or nothing.
# Listed is what decides how the database is REACHED and TRUSTED (address,
# TLS, authentication) -- that has to be the same for the backup as for the
# API server. Deliberately not listed is what shapes the server's own session
# (options, application_name, client_encoding, keepalives ...): a statement
# timeout the API sets for itself would end a long dump.
_pg_env_for() {
    case "$1" in
        host) echo PGHOST ;;
        hostaddr) echo PGHOSTADDR ;;
        port) echo PGPORT ;;
        sslmode) echo PGSSLMODE ;;
        sslrootcert) echo PGSSLROOTCERT ;;
        sslcert) echo PGSSLCERT ;;
        sslkey) echo PGSSLKEY ;;
        sslcrl) echo PGSSLCRL ;;
        sslcrldir) echo PGSSLCRLDIR ;;
        sslsni) echo PGSSLSNI ;;
        sslcertmode) echo PGSSLCERTMODE ;;
        sslnegotiation) echo PGSSLNEGOTIATION ;;
        ssl_min_protocol_version) echo PGSSLMINPROTOCOLVERSION ;;
        ssl_max_protocol_version) echo PGSSLMAXPROTOCOLVERSION ;;
        requirepeer) echo PGREQUIREPEER ;;
        channel_binding) echo PGCHANNELBINDING ;;
        require_auth) echo PGREQUIREAUTH ;;
        gssencmode) echo PGGSSENCMODE ;;
        krbsrvname) echo PGKRBSRVNAME ;;
        gsslib) echo PGGSSLIB ;;
        connect_timeout) echo PGCONNECT_TIMEOUT ;;
        target_session_attrs) echo PGTARGETSESSIONATTRS ;;
        passfile) echo PGPASSFILE ;;
        service) echo PGSERVICE ;;
    esac
}

# db_env_from_url URL -> export the libpq variables (PGHOST, PGPORT, PGUSER,
# PGPASSWORD, PGDATABASE, PGSSLMODE ...) for a URL like
# "postgresql+psycopg://user:pass@host:5432/dbname?sslmode=verify-full".
#
# Kubernetes provides only DATABASE_URL (one secret, single source of truth);
# Docker Compose instead sets the PG* variables directly, in which case this
# is never called. The URL is read the way the API server reads it, so that
# the backup connects with the same account to the same database over a
# connection that is trusted the same way:
#   * the driver suffix of the scheme ("+psycopg") is dropped (pg_dump/psql
#     speak libpq),
#   * user name and password end at the FIRST "@"; user name, password,
#     database and the values of the query are percent-decoded, so a password
#     may contain any character (written %40 for "@", %3A for ":" ...),
#   * a host in square brackets is an IPv6 address; without a port it is 5432,
#   * of the query, the keywords of _pg_env_for are exported; the others are
#     named in one log line (names only) and not applied. A name that is none
#     of the keywords below is not repeated: it may be the rest of a password
#     with an unencoded "&". The last of a repeated keyword counts.
# A URL the API server could not use either ends the script (die) with the
# reason: no scheme, a port that is no number, %00. So does an "@" left where
# none belongs -- in the host, in the database or in the query: it separates
# credentials and address, and what stands before it may be a part of the
# password. pg_dump would repeat that part as the name of a host it cannot find.
# In the query it belongs only to a keyword whose value is a path or free text
# (sslrootcert, application_name ...), to a socket (host=/run/x or host=@x) and to
# the switches in options (options=-c ...); everywhere else it is written %40.
# No message contains the URL or a part of it -- it holds the password. Nothing
# is exported in that case.
db_env_from_url() {
    _du_at="DATABASE_URL: an @ in the user name or password must be written %40"
    case "$1" in
        *://*) _du_rest="${1#*://}" ;;                 # drop scheme
        *) die "DATABASE_URL: no scheme (expected postgresql://...)" ;;
    esac

    # user[:password]@ -- only when the part before the first "@" can be a
    # user name: one that runs into a "/" first is no user name, the "@" then
    # belongs to the path or the query.
    _du_user=""; _du_pass=""; _du_has_pass=""
    case "$_du_rest" in
        *@*)
            _du_info="${_du_rest%%@*}"
            _du_name="${_du_info%%:*}"
            case "$_du_name" in
                */*) ;;
                *)
                    _du_rest="${_du_rest#*@}"
                    _du_user="$_du_name"
                    case "$_du_info" in
                        *:*) _du_pass="${_du_info#*:}"; _du_has_pass=1 ;;
                    esac
                    ;;
            esac
            ;;
    esac

    # host[:port][/database][?query]
    case "$_du_rest" in
        *\?*) _du_query="${_du_rest#*\?}"; _du_rest="${_du_rest%%\?*}" ;;
        *) _du_query="" ;;
    esac
    case "$_du_rest" in
        */*) _du_db="${_du_rest#*/}"; _du_hostport="${_du_rest%%/*}" ;;
        *) _du_db=""; _du_hostport="$_du_rest" ;;
    esac
    case "$_du_hostport" in
        \[*\]*)                                        # [IPv6]:port
            _du_host="${_du_hostport#\[}"; _du_host="${_du_host%%\]*}"
            _du_port="${_du_hostport#*\]}"; _du_port="${_du_port#:}"
            ;;
        *:*) _du_host="${_du_hostport%%:*}"; _du_port="${_du_hostport#*:}" ;;
        *) _du_host="$_du_hostport"; _du_port="" ;;
    esac
    case "$_du_host" in
        *@*) die "$_du_at" ;;
    esac
    case "$_du_db" in
        *@*) die "$_du_at (also in the name of the database; a / in the user name is %2F)" ;;
    esac
    case "$_du_port" in
        *[!0-9]*) die "DATABASE_URL: the port is not a number" ;;
    esac

    pct_decode "$_du_user" || die "DATABASE_URL: %00 cannot be part of a value"
    _du_user="$_pct"
    pct_decode "$_du_pass" || die "DATABASE_URL: %00 cannot be part of a value"
    _du_pass="$_pct"
    pct_decode "$_du_db" || die "DATABASE_URL: %00 cannot be part of a value"
    _du_db="$_pct"

    # The query, read completely BEFORE anything is exported: a URL that is
    # refused half-way must not leave half of its settings behind.
    _du_exports=""; _du_skipped=""; _du_n=0
    while [ -n "$_du_query" ]; do
        _du_pair="${_du_query%%&*}"
        case "$_du_query" in
            *"&"*) _du_query="${_du_query#*&}" ;;
            *) _du_query="" ;;
        esac
        [ -n "$_du_pair" ] || continue
        _du_key="${_du_pair%%=*}"
        case "$_du_pair" in
            *=*) _du_val="${_du_pair#*=}" ;;
            *) _du_val="" ;;
        esac
        # In a query a "+" stands for a blank (not so in the credentials).
        while :; do
            case "$_du_val" in
                *+*) _du_val="${_du_val%%+*} ${_du_val#*+}" ;;
                *) break ;;
            esac
        done
        pct_decode "$_du_key" || die "DATABASE_URL: %00 cannot be part of a value"
        _du_key="$_pct"
        pct_decode "$_du_val" || die "DATABASE_URL: %00 cannot be part of a value"
        _du_val="$_pct"
        case "$_du_pair" in
            *@*)
                case "$_du_key:$_du_val" in
                    sslrootcert:*|sslcert:*|sslkey:*|sslcrl:*|sslcrldir:*) ;;
                    sslkeylogfile:*|passfile:*|servicefile:*|sslpassword:*) ;;
                    application_name:*|fallback_application_name:*|oauth_*:*) ;;
                    host:/*|host:@*|options:-*) ;;
                    *) die "$_du_at" ;;
                esac
                ;;
        esac
        _du_var="$(_pg_env_for "$_du_key")"
        if [ -z "$_du_var" ]; then
            case "$_du_key" in
                user|password|dbname|options|application_name|fallback_application_name) ;;
                client_encoding|keepalives|keepalives_idle|keepalives_interval) ;;
                keepalives_count|tcp_user_timeout|load_balance_hosts|replication) ;;
                sslcompression|sslpassword|sslkeylogfile|gssdelegation) ;;
                oauth_issuer|oauth_client_id|oauth_client_secret|oauth_scope) ;;
                scram_client_key|scram_server_key|servicefile) ;;
                min_protocol_version|max_protocol_version) ;;
                *) _du_key="(unknown name)" ;;
            esac
            _du_skipped="${_du_skipped} ${_du_key}"
            continue
        fi
        if [ "$_du_var" = PGPORT ]; then
            case "$_du_val" in
                ""|*[!0-9]*) die "DATABASE_URL: the port is not a number" ;;
            esac
        fi
        # Kept in numbered variables until the whole query is read.
        _du_n=$((_du_n + 1))
        eval "_du_var_${_du_n}=\$_du_var; _du_val_${_du_n}=\$_du_val"
    done

    [ -z "$_du_host" ] || export PGHOST="$_du_host"
    export PGPORT="${_du_port:-5432}"
    [ -z "$_du_user" ] || export PGUSER="$_du_user"
    [ -z "$_du_has_pass" ] || export PGPASSWORD="$_du_pass"
    [ -z "$_du_db" ] || export PGDATABASE="$_du_db"
    _du_i=0
    while [ "$_du_i" -lt "$_du_n" ]; do
        _du_i=$((_du_i + 1))
        eval "export \"\$_du_var_${_du_i}=\$_du_val_${_du_i}\""
    done
    [ -z "$_du_skipped" ] || log info connect \
        "DATABASE_URL: not applied to backup and restore:${_du_skipped}"
    return 0
}

# --------------------------------------------------------------------------
# Database introspection (no Alembic binary required)
# --------------------------------------------------------------------------

# psql_scalar SQL -> prints a single scalar result (empty on error/no rows).
# -A unaligned, -t tuples-only, -q quiet: yields a bare value with no headers.
psql_scalar() {
    psql -Atq -c "$1" 2>/dev/null
}

# db_alembic_head -> current migration revision stored in the database.
# This value travels *inside* every dump, so a restored dump always carries the
# schema version it was taken at; the API migrates it forward on its next start.
db_alembic_head() {
    _head="$(psql_scalar 'SELECT version_num FROM alembic_version LIMIT 1;')"
    [ -n "$_head" ] && printf '%s' "$_head" || printf 'unknown'
}

# db_server_version_num -> numeric PostgreSQL server version (e.g. 160004).
db_server_version_num() {
    _v="$(psql_scalar 'SHOW server_version_num;')"
    [ -n "$_v" ] && printf '%s' "$_v" || printf '0'
}

# db_major_version -> PostgreSQL major version (e.g. 16), derived from the
# numeric server version. Used by the restore major-version guard.
db_major_version() {
    _num="$(db_server_version_num)"
    printf '%s' "$(( _num / 10000 ))"
}

# db_table_rows -> newline-separated "relname n_live_tup" pairs for user tables.
# Uses the planner's live-tuple estimate (pg_stat_user_tables): cheap and exactly
# the "rough plausibility" the manifest promises -- not an exact count.
db_table_rows() {
    psql_scalar "SELECT relname || ' ' || n_live_tup FROM pg_stat_user_tables ORDER BY relname;"
}

# --------------------------------------------------------------------------
# Encryption at rest (optional, roadmap B5)
# --------------------------------------------------------------------------
#
# We use GnuPG symmetric encryption (AES-256). It is the right tool for an
# *unattended* backup: the passphrase is fed on a file descriptor
# (--passphrase-fd), so no terminal is required and it never appears in a
# process list. The image built from deploy/backup/Dockerfile ships gpg; the
# plain postgres:16-alpine base does not.

# encryption_dropped -> true (0) when no BACKUP_PASSPHRASE is set although
# BACKUP_DIR holds an encrypted backup: encryption was in use here and is not
# any more. That is either intended or a setting lost on the way (an update, a
# new server), and only the operator can tell -- so the caller reports it and
# the backup is written all the same (an unencrypted backup is worth more than
# none). Stays true until retention has removed the last encrypted backup.
# False with a passphrase, and in a directory that never held an encrypted one.
encryption_dropped() {
    [ -z "$BACKUP_PASSPHRASE" ] || return 1
    for _ed in "${BACKUP_DIR}/${BACKUP_PREFIX}"-*.dump.gpg; do
        [ -f "$_ed" ] && return 0                 # no match: the pattern itself
    done
    return 1
}

# gpg_home -> a private, throwaway GNUPGHOME so gpg never complains about home
# permissions and leaves no state behind (symmetric encryption needs no keyring).
gpg_home() {
    _gh="$(mktemp -d)"
    printf '%s' "$_gh"
}

# dump_encrypted TARGET WORKDIR -> dumps the database straight into the
# encrypted file TARGET. The dump runs through a pipe from pg_dump to gpg: at no
# moment is there a readable copy on any disk, so nothing has to be removed
# afterwards, however the run ends.
#   * WORKDIR is an existing private folder of the caller (it holds the named
#     pipe and serves as gpg's home); the caller removes it.
#   * Both programs run in the background, their process ids are in _dump_pid
#     and _gpg_pid (empty again once they have ended). The shell only waits, so
#     a signal is handled at once and the caller can stop them.
#   * Returns 0 when both succeeded, 1 when the encryption failed, 2 when the
#     dump failed. A failing gpg also breaks the pipe under pg_dump, hence gpg
#     is asked first; gpg itself does not mind a dump that ends early. TARGET is
#     incomplete or missing unless 0 is returned; the caller removes it.
dump_encrypted() {
    _de_target="$1"; _de_work="$2"; _de_dump=0; _de_gpg=0
    mkfifo "${_de_work}/dump" || return 1
    pg_dump -Fc --serializable-deferrable > "${_de_work}/dump" &
    _dump_pid=$!
    gpg --homedir "$_de_work" --batch --yes --quiet \
        --passphrase-fd 3 --pinentry-mode loopback \
        --symmetric --cipher-algo AES256 --output "$_de_target" \
        < "${_de_work}/dump" 3<<EOF &
$BACKUP_PASSPHRASE
EOF
    _gpg_pid=$!
    wait "$_dump_pid" || _de_dump=$?
    _dump_pid=""
    wait "$_gpg_pid" || _de_gpg=$?
    _gpg_pid=""
    [ "$_de_gpg" -eq 0 ] || return 1
    [ "$_de_dump" -eq 0 ] || return 2
}

# decrypt_file ENCFILE PLAINOUT -> decrypts ENCFILE to PLAINOUT for restore/verify.
decrypt_file() {
    _enc="$1"; _out="$2"
    case "$_enc" in
        *.gpg)
            command -v gpg >/dev/null 2>&1 || die "encrypted dump ($_enc) but gpg not installed"
            _gh="$(gpg_home)"
            printf '%s' "$BACKUP_PASSPHRASE" | gpg --homedir "$_gh" --batch --yes --quiet \
                --passphrase-fd 0 --pinentry-mode loopback \
                --decrypt --output "$_out" "$_enc" \
                || { rm -rf "$_gh"; die "gpg decryption failed (wrong BACKUP_PASSPHRASE?)"; }
            rm -rf "$_gh"
            ;;
        *)
            die "decrypt_file: unsupported encrypted format ($_enc) -- expected a .gpg dump"
            ;;
    esac
}

# --------------------------------------------------------------------------
# Date arithmetic for GFS retention (no external `date -d` parsing needed)
# --------------------------------------------------------------------------

# epoch_day YEAR MONTH DAY -> integer days since 1970-01-01 (may be negative).
# Howard Hinnant's branch-free days_from_civil algorithm, in pure POSIX integer
# arithmetic so it is identical on busybox ash and on the host (unit-testable).
# We derive daily/weekly/monthly retention buckets from the dump's own timestamp
# rather than from file mtimes, so retention is deterministic and tool-agnostic.
epoch_day() {
    # Strip leading zeros first: "08"/"09" would otherwise be read as invalid
    # octal inside $(( )) (true on busybox ash too). The sed keeps one digit.
    _y="$(printf '%s' "$1" | sed 's/^0*\([0-9]\)/\1/')"
    _m="$(printf '%s' "$2" | sed 's/^0*\([0-9]\)/\1/')"
    _d="$(printf '%s' "$3" | sed 's/^0*\([0-9]\)/\1/')"
    # Shift so that March is month 0 (leap day lands at the end of the year).
    if [ "$_m" -le 2 ]; then _y=$(( _y - 1 )); fi
    _era=$(( ( _y >= 0 ? _y : _y - 399 ) / 400 ))
    _yoe=$(( _y - _era * 400 ))                        # [0, 399]
    if [ "$_m" -gt 2 ]; then _mp=$(( _m - 3 )); else _mp=$(( _m + 9 )); fi
    _doy=$(( (153 * _mp + 2) / 5 + _d - 1 ))           # [0, 365]
    _doe=$(( _yoe * 365 + _yoe / 4 - _yoe / 100 + _doy ))
    printf '%s' "$(( _era * 146097 + _doe - 719468 ))"
}

# --------------------------------------------------------------------------
# Manifest
# --------------------------------------------------------------------------

# write_manifest FILE NAME TARGET ENCRYPTED [ON_DEMAND] -> writes the manifest of
# the finished dump FILE to TARGET. NAME is the file name the backup is going to
# have; FILE and TARGET are still hidden files, the caller gives both their names
# (see backup-once.sh). ENCRYPTED and ON_DEMAND (default "false"; see
# is_on_demand) are "true"/"false". The manifest is the audit/verification record
# for a backup: timestamp, versions, Alembic head, size, sha256 and a rough
# per-table row estimate. It is consumed by restore.sh (integrity + version
# guards) and by the optional read-only GET /admin/backups view. Fails when it
# cannot be written completely.
write_manifest() {
    _asked="${5:-false}"
    _size="$(wc -c < "$1" | tr -d ' ')"
    _sha="$(checksum "$1")"
    if ! is_checksum "$_sha"; then   # no restore would accept such a manifest
        log error manifest "sha256sum gave no usable checksum of the backup"
        return 1
    fi

    # Build the per-table row-count object from "relname count" pairs.
    _tmp_rows="$(db_table_rows)"
    _rows_json="$(
        _first=1
        printf '%s\n' "$_tmp_rows" | while IFS=' ' read -r _rel _cnt; do
            [ -n "$_rel" ] || continue
            if [ "$_first" -eq 1 ]; then _first=0; else printf ','; fi
            printf '"%s":%s' "$_rel" "$_cnt"
        done
    )"

    cat > "$3" <<EOF
{
  "file": "$2",
  "created_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "app_version": "${PROCWORKS_VERSION}",
  "alembic_head": "$(db_alembic_head)",
  "pg_server_version_num": $(db_server_version_num),
  "pg_major_version": $(db_major_version),
  "size_bytes": ${_size},
  "sha256": "${_sha}",
  "encrypted": $4,
  "on_demand": ${_asked},
  "table_rows": { ${_rows_json} }
}
EOF
}

# manifest_value MANIFEST KEY -> extract a scalar string/number value for KEY.
# A tiny grep/sed reader so we do not depend on jq being present in the image.
manifest_value() {
    grep -o "\"$2\"[[:space:]]*:[[:space:]]*\"\{0,1\}[^\",}]*" "$1" \
        | head -n1 | sed 's/.*:[[:space:]]*"\{0,1\}//'
}

# --------------------------------------------------------------------------
# Retention (Grandfather-Father-Son)
# --------------------------------------------------------------------------

# Backups made on demand ("back up now", the self-test) have a retention of
# their own and never take a place among the daily, weekly or monthly ones: the
# newest ON_DEMAND_KEEP of them, and none older than the settings keep anything.
ON_DEMAND_KEEP=5

# is_on_demand BASENAME -> true if the manifest says the backup was made on
# demand. One with a manifest from before there was this mark counts as one of the
# schedule.
is_on_demand() {
    _mf="${BACKUP_DIR}/$(printf '%s' "$1" | sed 's/\.dump.*$//').manifest.json"
    [ -f "$_mf" ] && [ "$(manifest_value "$_mf" on_demand)" = "true" ]
}

# dump_files -> newline-separated basenames of all dumps in BACKUP_DIR, NEWEST
# FIRST, complete or not. ISO-8601 timestamps in the names sort lexically ==
# chronologically.
dump_files() {
    ls -1 "$BACKUP_DIR" 2>/dev/null \
        | grep -E "^${BACKUP_PREFIX}-[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}\.dump" \
        | sort -r
}

# has_manifest BASENAME -> true if the dump BASENAME is a complete backup: there is
# a manifest, it names this very file (of the two forms "….dump" and "….dump.gpg" of
# one minute, only one is the backup), and it holds a checksum (see is_checksum).
# Every version of these scripts has written both; without one of them the manifest
# is damaged, and the dump cannot be the latest backup.
has_manifest() {
    _hm="${BACKUP_DIR}/${1%%.dump*}.manifest.json"
    [ -s "$_hm" ] && [ "$(manifest_value "$_hm" file)" = "$1" ] || return 1
    is_checksum "$(manifest_value "$_hm" sha256)"
}

# list_dumps -> newline-separated basenames of the backups, NEWEST FIRST. A backup
# is a dump together with its manifest; a dump alone is none and appears nowhere:
# not as "the latest", not in the index, and it takes no place in the retention.
# Nor is it deleted (see lone_dump).
list_dumps() {
    dump_files | while IFS= read -r _ld; do
        if has_manifest "$_ld"; then printf '%s\n' "$_ld"; fi
    done
}

# lone_dump PHASE BASENAME -> the one log line about a dump that is no backup (see
# has_manifest): it has no manifest of its own, or a damaged one -- then an intact
# copy of the manifest makes it a backup again. No script here deletes such a dump,
# renames it or writes over it, however old it is: it may be one the operator has put
# there. verify.sh and restore.sh need the manifest (checksum, versions), also with
# --file.
lone_dump() {
    _lm="${BACKUP_DIR}/${2%%.dump*}.manifest.json"
    if [ -s "$_lm" ]; then
        case "$(manifest_value "$_lm" file)" in
            ""|"$2")
                log warn "$1" "$2 has a damaged manifest (no file name or no checksum in it): it is not used as a backup and not deleted. Put an intact copy of $(basename "$_lm") in its place, or restore it by hand with pg_restore"
                return 0 ;;
        esac
    fi
    log warn "$1" "$2 has no manifest of its own: it is not used as a backup and not deleted. Remove it, or restore it by hand with pg_restore (restore.sh needs the manifest)"
}

# select_latest PHASE -> sets _base to the name of the newest backup; ends the
# script (die) when there is none. A newer dump that is no backup is named in the
# log, so that nobody takes the one before it for the newest without knowing.
select_latest() {
    _base="$(list_dumps | head -n1)"
    for _sl in $(dump_files); do                  # names without blanks
        [ "$_sl" != "$_base" ] || break
        lone_dump "$1" "$_sl"
    done
    [ -n "$_base" ] || die "no backups found in $BACKUP_DIR (a dump without its manifest is none)"
}

# remove_leftovers -> removes what a run that was ended the hard way left in
# BACKUP_DIR: hidden ".partial" files (a dump, a manifest), one log line each. Only
# what is older than a day, so never the file of a run that is still writing.
# Nothing with a name of a backup is touched. Never fails.
remove_leftovers() {
    find "$BACKUP_DIR" -maxdepth 1 -name ".${BACKUP_PREFIX}-*.partial" -mmin +1440 2>/dev/null \
        | while IFS= read -r _lo; do
            if rm -f "$_lo"; then log info cleanup "removed the unfinished $(basename "$_lo")"; fi
        done
    return 0
}

# name_lone_dumps -> one log line for each dump that is no backup (see lone_dump).
name_lone_dumps() {
    for _nl in $(dump_files); do                  # names without blanks
        has_manifest "$_nl" || lone_dump check "$_nl"
    done
}

# dump_epoch_day BASENAME -> epoch day derived from the timestamp in the name.
# Extracts year/month/day separately and passes them as explicit arguments, so
# it does not rely on word-splitting behaviour (which differs across shells).
dump_epoch_day() {
    _yy="$(printf '%s' "$1" | sed -E "s/^${BACKUP_PREFIX}-([0-9]{4})-[0-9]{2}-[0-9]{2}T.*/\1/")"
    _mm="$(printf '%s' "$1" | sed -E "s/^${BACKUP_PREFIX}-[0-9]{4}-([0-9]{2})-[0-9]{2}T.*/\1/")"
    _dd="$(printf '%s' "$1" | sed -E "s/^${BACKUP_PREFIX}-[0-9]{4}-[0-9]{2}-([0-9]{2})T.*/\1/")"
    epoch_day "$_yy" "$_mm" "$_dd"
}

# dump_month_key BASENAME -> YYYYMM integer (monthly bucket).
dump_month_key() {
    printf '%s' "$1" | sed -E "s/^${BACKUP_PREFIX}-([0-9]{4})-([0-9]{2})-.*/\1\2/"
}

# check_retention -> true if every BACKUP_KEEP_* is a whole number (0 and up, at
# most nine digits; a leading zero is dropped, the shell would read it as octal).
# Otherwise false, and _keep_problem names the settings and what they have to be --
# not what stands there: a value in the wrong line may be anything. Empty counts as
# not set (see the defaults above).
check_retention() {
    _keep_problem=""
    for _cr in BACKUP_KEEP_DAILY BACKUP_KEEP_WEEKLY BACKUP_KEEP_MONTHLY; do
        eval "_cr_value=\$$_cr"
        case "$_cr_value" in
            ""|*[!0-9]*|??????????*) _keep_problem="${_keep_problem}${_keep_problem:+, }$_cr" ;;
            0?*)
                while [ "${_cr_value#0?}" != "$_cr_value" ]; do _cr_value="${_cr_value#0}"; done
                eval "$_cr=\$_cr_value"
                ;;
        esac
    done
    [ -n "$_keep_problem" ] || return 0
    _keep_problem="$_keep_problem: not a whole number like 14"
    return 1
}

# prune -> apply GFS retention, deleting dumps (and their manifests) that no
# rule keeps. A dump of the schedule is KEPT if any of the following holds:
#   * it is the newest one, or among the newest BACKUP_KEEP_DAILY of the schedule, or
#   * it is the newest such dump in its ISO week, among the newest KEEP_WEEKLY weeks, or
#   * it is the newest such dump in its calendar month, among the newest KEEP_MONTHLY months.
# 0 switches a rule off; the newest one stays also with all three at 0.
# A dump made on demand (is_on_demand) is counted by none of them, so that any
# number of them leaves the others alone. It is KEPT if it is among the newest
# ON_DEMAND_KEEP and not older than the longest span the settings describe.
# Idempotent: running it repeatedly on an unchanged set deletes nothing.
# Nothing is deleted before it is clear for every dump whether it is kept: with a
# setting that is no number, or a name whose date cannot be read, prune says so and
# returns 1 with all dumps still there. It also returns 1 when a dump that is due
# cannot be deleted.
prune() {
    check_retention || { log error prune "no old backup is deleted: $_keep_problem"; return 1; }
    _stock="$(list_dumps)"
    [ -n "$_stock" ] || { log info prune "no dumps to prune"; return 0; }

    _oldest="$BACKUP_KEEP_DAILY"      # the longest span of the settings, in days
    [ $(( BACKUP_KEEP_WEEKLY * 7 )) -le "$_oldest" ] || _oldest=$(( BACKUP_KEEP_WEEKLY * 7 ))
    [ $(( BACKUP_KEEP_MONTHLY * 31 )) -le "$_oldest" ] || _oldest=$(( BACKUP_KEEP_MONTHLY * 31 ))
    _oldest=$(( $(epoch_day "$(date -u +%Y)" "$(date -u +%m)" "$(date -u +%d)") - _oldest ))

    # The sets are lists with a blank around each entry; names have none, see
    # dump_files. No temporary files: without room for them nothing would be kept.
    _keep=" "; _weeks=" "; _months=" "
    _asked_count=0; _count=0; _week_count=0; _month_count=0
    for _b in $_stock; do             # newest first
        _day="$(dump_epoch_day "$_b")"
        _month="$(dump_month_key "$_b")"
        case "$_day:$_month" in
            :*|*:|*[!0-9:]*) log error prune "no old backup is deleted: no date in $_b"; return 1 ;;
        esac
        if is_on_demand "$_b"; then
            _asked_count=$(( _asked_count + 1 ))
            if [ "$_asked_count" -le "$ON_DEMAND_KEEP" ] && [ "$_day" -ge "$_oldest" ]; then
                _keep="$_keep$_b "
            fi
            continue
        fi
        _count=$(( _count + 1 ))
        if [ "$_count" -eq 1 ] || [ "$_count" -le "$BACKUP_KEEP_DAILY" ]; then
            _keep="$_keep$_b "
        fi
        _week=$(( (_day + 3) / 7 ))   # +3 aligns bucket boundaries to Monday
        case "$_weeks" in
            *" $_week "*) ;;
            *)
                _weeks="$_weeks$_week "; _week_count=$(( _week_count + 1 ))
                [ "$_week_count" -gt "$BACKUP_KEEP_WEEKLY" ] || _keep="$_keep$_b "
                ;;
        esac
        case "$_months" in
            *" $_month "*) ;;
            *)
                _months="$_months$_month "; _month_count=$(( _month_count + 1 ))
                [ "$_month_count" -gt "$BACKUP_KEEP_MONTHLY" ] || _keep="$_keep$_b "
                ;;
        esac
    done

    # -- Delete everything not in the keep set --------------------------------
    _undeleted=0
    for _b in $_stock; do
        case "$_keep" in *" $_b "*) continue ;; esac
        # The manifest only after the dump is gone: a dump keeps its manifest.
        if rm -f "${BACKUP_DIR}/${_b}" && rm -f "${BACKUP_DIR}/${_b%%.dump*}.manifest.json"; then
            log info prune "deleted $_b"
        else
            _undeleted=1
            log error prune "could not delete $_b"
        fi
    done
    [ "$_undeleted" -eq 0 ] || return 1
    log info prune "retention applied (daily=$BACKUP_KEEP_DAILY weekly=$BACKUP_KEEP_WEEKLY monthly=$BACKUP_KEEP_MONTHLY on-demand=$ON_DEMAND_KEEP)"
}

# --------------------------------------------------------------------------
# Off-site sync + alerting hooks (optional)
# --------------------------------------------------------------------------

# sync_offsite -> run the operator-provided off-site copy command, if any.
# A local backup does not survive a total loss of the server.
sync_offsite() {
    [ -n "$BACKUP_SYNC_CMD" ] || return 0
    log info sync "running off-site sync hook"
    if sh -c "$BACKUP_SYNC_CMD"; then
        log info sync "off-site sync succeeded"
    else
        log error sync "off-site sync FAILED"
        alert error "off-site sync failed"
        return 1
    fi
}

# alert_tool -> prints the program alerts are sent with: curl where an image has
# it, else wget (part of the postgres:16-alpine image, https included); fails
# when there is neither.
alert_tool() {
    for _at in curl wget; do
        if command -v "$_at" >/dev/null 2>&1; then printf '%s' "$_at"; return 0; fi
    done
    return 1
}

# post_alert JSON ERRORS -> one POST to BACKUP_ALERT_WEBHOOK; what the program
# says goes to the file ERRORS (a failure; from curl also the status, because it
# takes a redirect for a success). Fails when the target cannot be reached, is not
# trusted or answers with an error status.
# It ends after 20 s at the latest (10 s without an answer), whatever the target
# does, and nothing it started outlives it:
#   * The program runs as the head of a process group of its own (`setsid`), and
#     that whole group is ended afterwards. For https, busybox wget starts a
#     helper (ssl_client) that would otherwise stay as long as the target keeps
#     the connection open.
#   * The limit is enforced with KILL (`timeout -s KILL`): a run that is already
#     reporting its failure ignores TERM, and so does every program it starts.
#   * Nobody waits for the output of the program, only for its end; hence a file
#     and no command substitution around this function.
# Both tools are part of busybox and of every common Linux image. Without
# `setsid` a helper can stay behind, without `timeout` only the 10 s apply;
# neither makes the caller wait for the helper.
# Runs in a subshell: a signal to the script is handled when it has ended.
post_alert() (
    _pa_errors="$2"
    case "$(alert_tool)" in
        curl)
            set -- curl -fsS -m 10 -o /dev/null -w 'answered: %{http_code}' \
                -X POST -H 'Content-Type: application/json' \
                -d "$1" "$BACKUP_ALERT_WEBHOOK" ;;
        *)
            set -- wget -q -T 10 -O /dev/null \
                --header 'Content-Type: application/json' \
                --post-data "$1" "$BACKUP_ALERT_WEBHOOK" ;;
    esac
    if command -v timeout >/dev/null 2>&1; then set -- timeout -s KILL 20 "$@"; fi
    _pa_group=""
    if command -v setsid >/dev/null 2>&1; then _pa_group=1; set -- setsid "$@"; fi
    "$@" >"$_pa_errors" 2>&1 &
    _pa_pid=$!
    _pa_status=0
    wait "$_pa_pid" || _pa_status=$?
    if [ -n "$_pa_group" ]; then kill -KILL "-$_pa_pid" || true; fi
    exit "$_pa_status"
) 2>/dev/null

# alert STATUS MESSAGE -> POST a small JSON payload to BACKUP_ALERT_WEBHOOK.
# Operational (not the app's own webhook/outbox) to avoid coupling. Always
# succeeds: an alert that cannot be delivered never fails a backup, it is
# logged. No part of the address is logged, not even the name of the host: any
# of it may be a secret, and with an unencoded character in a password the
# program takes a part of the password for the host or the port. What the
# program says is therefore never repeated; it only selects one of our own
# sentences. The one thing taken over is the status the target answered, and of
# that nothing but three digits: the words next to it are the target's own.
# Known limit: wget takes a redirect that names no new address (302 without
# "Location") for a success, so nothing is logged then. curl reports it.
alert() {
    [ -n "$BACKUP_ALERT_WEBHOOK" ] || return 0
    if ! alert_tool >/dev/null; then
        log warn alert "neither curl nor wget is installed, cannot alert"
        return 0
    fi
    _al_text="$(printf '%s' "$2" | sed 's/[\\"]/\\&/g')"
    # Without room for a temporary file only the reason of a failure is lost.
    _al_errors="$(mktemp 2>/dev/null)" || _al_errors=""
    _al_status=0
    post_alert "{\"status\":\"$1\",\"message\":\"${_al_text}\",\"ts\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\"}" \
        "${_al_errors:-/dev/null}" || _al_status=$?
    _al_said=""
    if [ -n "$_al_errors" ]; then
        # The beginning is enough: the target decides how long its answer is.
        _al_said="$(head -c 1000 "$_al_errors" 2>/dev/null)" || _al_said=""
        rm -f "$_al_errors"
    fi
    case "$_al_status:$_al_said" in
        0:*"answered: 3"[0-9][0-9]*)
            _al_why="the alert target answered with a redirect, set the address it leads to" ;;
        0:*) return 0 ;;
        124:*|137:*) _al_why="no complete answer within 20 seconds" ;;    # ended by timeout
        *"returned error: "*)
            # "HTTP/1.1 500 words" (wget) or "500" (curl)
            _al_code="${_al_said#*returned error: }"
            case "$_al_code" in HTTP/*" "*) _al_code="${_al_code#* }" ;; esac
            case "$_al_code" in
                [1-9][0-9][0-9]|[1-9][0-9][0-9][!0-9]*)
                    _al_why="the alert target returned error: $(printf '%.3s' "$_al_code")" ;;
                *) _al_why="the alert target returned an error" ;;
            esac ;;
        *"certificate verify failed"*|*"SSL certificate"*|*"no alternative certificate"*)
            _al_why="the certificate of the alert target is not trusted" ;;
        *"bad port"*|*"Port number"*)
            _al_why="the address is not valid (characters like / ? # in a password have to be percent-encoded)" ;;
        *"bad address"*|*"resolve host"*) _al_why="the host name was not found" ;;
        *"onnection refused"*) _al_why="connection refused" ;;
        *"ould not connect to server"*) _al_why="no connection (refused or not reachable)" ;;
        *unreachable*) _al_why="the host cannot be reached" ;;
        *"timed out"*|*"imeout was reached"*) _al_why="the connection or the download timed out" ;;
        *) _al_why="no usable answer from the alert target" ;;
    esac
    log warn alert "alert not delivered: $_al_why"
}

# check_alerting -> says once, at the start of the service, when alerts were
# asked for but cannot be sent. Otherwise nobody would notice before the day an
# alert is missing.
check_alerting() {
    [ -n "$BACKUP_ALERT_WEBHOOK" ] || return 0
    alert_tool >/dev/null || log error alert \
        "BACKUP_ALERT_WEBHOOK is set, but neither curl nor wget is installed: no alert will be sent"
}

# mark_success -> update the last-success marker used for trivial monitoring. In one
# step: whoever reads it finds the old or the new time, never an empty file.
mark_success() {
    date -u +%Y-%m-%dT%H:%M:%SZ > "${BACKUP_DIR}/.last-success.new"
    mv -f "${BACKUP_DIR}/.last-success.new" "${BACKUP_DIR}/.last-success"
}

# --------------------------------------------------------------------------
# Control surface for the read-only admin view (roadmap B6)
# --------------------------------------------------------------------------

# prepare_control_dir -> make BACKUP_CONTROL_DIR usable as the surface shared
# with the API, which runs as another user: it has to create its .run-now
# trigger there, so everybody may write -- but with the sticky bit (mode 1777,
# like /tmp). In such a directory a file can only be removed or renamed by its
# owner or by the owner of the directory: the API can drop its trigger, but it
# can neither replace nor delete the index this container publishes, and this
# container (owner of the directory) can still consume the trigger.
#   * No-op when BACKUP_CONTROL_DIR is empty (Kubernetes has no such surface).
#   * Also called on a directory that already exists: the mode is set again,
#     the files in it stay.
#   * Never fails: a directory that cannot be created or changed is left as it
#     is (publish_index reports when it cannot write).
prepare_control_dir() {
    [ -n "$BACKUP_CONTROL_DIR" ] || return 0
    mkdir -p "$BACKUP_CONTROL_DIR" 2>/dev/null || true
    chmod 1777 "$BACKUP_CONTROL_DIR" 2>/dev/null || true
}

# publish_index -> (re)write BACKUP_CONTROL_DIR/backups-index.json from the
# manifests, so the API can show the backup state WITHOUT any access to the
# dumps. The index is metadata only: it embeds the manifest object of each backup
# plus the last-success / last-verify timestamps. A manifest without its dump is
# no backup and is not listed (see list_dumps).
#   * Written atomically: the temporary file is created INSIDE the control
#     directory and renamed, one step on one file system. A temporary file
#     elsewhere would be copied across file systems (remove, then write), and
#     the API could read half an index or find none.
#   * No-op when BACKUP_CONTROL_DIR is empty.
#   * Never fails the caller: publishing is the last step of a backup, and a
#     control directory that cannot be written must not turn a finished
#     backup into a failed one -- it is logged as a warning instead.
publish_index() {
    [ -n "$BACKUP_CONTROL_DIR" ] || return 0
    mkdir -p "$BACKUP_CONTROL_DIR" 2>/dev/null || {
        log warn control "cannot create control dir $BACKUP_CONTROL_DIR"; return 0; }

    _ls=""; [ -f "${BACKUP_DIR}/.last-success" ] && _ls="$(cat "${BACKUP_DIR}/.last-success")"
    _lv=""; [ -f "${BACKUP_DIR}/.last-verify-success" ] && _lv="$(cat "${BACKUP_DIR}/.last-verify-success")"

    _idx_tmp="$(mktemp "${BACKUP_CONTROL_DIR}/.backups-index.XXXXXX" 2>/dev/null)" || {
        log warn control "cannot write to control dir $BACKUP_CONTROL_DIR"; return 0; }
    {
        printf '{\n'
        printf '  "generated_at": "%s",\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        printf '  "last_success": "%s",\n' "$_ls"
        printf '  "last_verify_success": "%s",\n' "$_lv"
        printf '  "backups": ['
        _first=1
        for _m in $(list_dumps); do                # names without blanks
            if [ "$_first" -eq 1 ]; then _first=0; else printf ','; fi
            printf '\n'
            cat "${BACKUP_DIR}/${_m%%.dump*}.manifest.json"
        done
        printf '\n  ]\n}\n'
    } > "$_idx_tmp"

    # Readable for the API before it gets its name (mktemp creates it 0600).
    chmod 0644 "$_idx_tmp" 2>/dev/null || true
    mv -f "$_idx_tmp" "${BACKUP_CONTROL_DIR}/backups-index.json" 2>/dev/null || {
        rm -f "$_idx_tmp"
        log warn control "cannot write to control dir $BACKUP_CONTROL_DIR"; return 0; }
    log info control "published backups-index.json"
}

# --------------------------------------------------------------------------
# The connection of this run. Last, because an unusable DATABASE_URL ends the
# script right here, and backup-once.sh then reports it with `alert`.
# --------------------------------------------------------------------------

# Auto-derive PG* from DATABASE_URL when no explicit PGHOST is provided.
# Not in run-scheduler.sh (it sets _no_database): the service itself talks to no
# database, and it has to stay for its runs to report what is wrong.
if [ -z "${_no_database:-}" ] && [ -z "${PGHOST:-}" ] && [ -n "${DATABASE_URL:-}" ]; then
    db_env_from_url "$DATABASE_URL"
fi

# How long pg_dump, pg_restore and psql wait for a connection, in seconds and
# per address of the database: a server that accepts the connection and says
# nothing ends the run with its reason instead of holding it for good. A value
# of the operator wins -- connect_timeout in DATABASE_URL, else
# PGCONNECT_TIMEOUT; 0 means no limit. It says nothing about the time after
# that: how long a dump may take depends on the size of the database.
[ -n "${PGCONNECT_TIMEOUT:-}" ] || export PGCONNECT_TIMEOUT=30
