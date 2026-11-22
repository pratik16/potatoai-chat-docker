#!/usr/bin/env bash
# PotatoAIHub nightly backup: Postgres + every Mongo DB -> sanity guard -> gpg
# public-key encryption -> put-only upload to a SEPARATE private S3 bucket.
#
# Usage (prod box, from cron):   /home/ubuntu/potatoaihub/docker/backup/backup.sh
# Config: BACKUP_* variables from the environment, else from BACKUP_ENV_FILE
# (default ~/potatoaihub/backup.env, mode 600). Names and the owner runbook are in
# docker/backup/README.md. Do NOT put them in .env.production: compose injects that
# file into app/queue/scheduler/websockets, and the backup key does not belong there.
#
# Exit codes (for cron / monitoring):
#   0 ok   2 config/precondition   3 dump/count failed   4 GUARD REFUSED (data looks
#   empty or far smaller than the last good backup; nothing uploaded)
#   5 encryption failed   6 upload failed   7 another backup is running
# Every non-zero exit alerts (BACKUP_HEALTHCHECK_URL and/or BACKUP_ALERT_WEBHOOK_URL).
#
# Safety:
#  * Never writes to, or restores into, any database. Read-only dumps via docker exec.
#  * Plaintext dumps exist only in BACKUP_WORK_DIR (mode 700) and are deleted on exit.
#  * The box holds only the gpg PUBLIC key; this script cannot decrypt its own output.
#  * The upload credential needs s3:PutObject only; it cannot list, read or delete,
#    so a compromised box cannot wipe or read past backups.
#  * The "last good" counts live in BACKUP_STATE_DIR and are only advanced after a
#    successful upload, so an empty-DB night is compared against real data.
{ set +x; } 2>/dev/null   # xtrace would print credential values
set -Eeuo pipefail
umask 077

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

# ── configuration (prod defaults) ────────────────────────────────────────────
BACKUP_ENV_FILE="${BACKUP_ENV_FILE:-$HOME/potatoaihub/backup.env}"
load_env_file "$BACKUP_ENV_FILE" 'BACKUP_[A-Z0-9_]+|PG_[A-Z_]+|MONGO_[A-Z_]+'
# The app's env file, read ONLY to refuse a BACKUP_BUCKET equal to the uploads bucket.
BACKUP_APP_ENV_FILE="${BACKUP_APP_ENV_FILE:-$HERE/../.env.production}"

BACKUP_BUCKET="${BACKUP_BUCKET:-}"
BACKUP_PREFIX="${BACKUP_PREFIX:-potatoaihub}"
BACKUP_GPG_RECIPIENT="${BACKUP_GPG_RECIPIENT:-}"
BACKUP_S3_ENDPOINT="${BACKUP_S3_ENDPOINT:-}"

PG_CONTAINER="${PG_CONTAINER:-potatoai_postgres}"
PG_USER="${PG_USER:-potatoai}"
PG_DB="${PG_DB:-potatoai_db}"
MONGO_CONTAINER="${MONGO_CONTAINER:-potatoai_mongodb}"
# "auto" = every database except admin/config/local, so a new vertical's DB is never
# silently left out. An explicit space-separated list is used as given.
MONGO_DBS="${MONGO_DBS:-auto}"
if [ -z "${MONGO_MAIN_DB:-}" ]; then
    if [ "$MONGO_DBS" = auto ]; then MONGO_MAIN_DB=potatoai_db; else MONGO_MAIN_DB="${MONGO_DBS%% *}"; fi
fi

BACKUP_STATE_DIR="${BACKUP_STATE_DIR:-$HOME/potatoaihub/backup-state}"
BACKUP_WORK_DIR="${BACKUP_WORK_DIR:-$BACKUP_STATE_DIR/work}"
BACKUP_LOG="${BACKUP_LOG:-$BACKUP_STATE_DIR/backup.log}"

# Guard tuning
BACKUP_MIN_RATIO="${BACKUP_MIN_RATIO:-0.5}"          # refuse if something drops below 50% of last good
BACKUP_GUARD_MIN_ROWS="${BACKUP_GUARD_MIN_ROWS:-10}" # per-DB totals smaller than this are not ratio-checked
BACKUP_GUARD_MIN_BYTES="${BACKUP_GUARD_MIN_BYTES:-65536}" # artifacts smaller than this are not size-checked
BACKUP_REQUIRED_TABLE="${BACKUP_REQUIRED_TABLE:-users}" # must exist and be non-empty
BACKUP_REQUIRED_MONGO_DB="${BACKUP_REQUIRED_MONGO_DB:-$MONGO_MAIN_DB}" # must exist and hold documents
BACKUP_GUARD_OBJECTS="${BACKUP_GUARD_OBJECTS:-pg:$PG_DB.users pg:$PG_DB.user_credits pg:$PG_DB.credit_ledger mongo:$MONGO_MAIN_DB.chats mongo:$MONGO_MAIN_DB.messages}"
BACKUP_FORCE="${BACKUP_FORCE:-0}"                    # 1 = skip the comparison with the last good backup (absolute checks still apply)
BACKUP_KEEP_LOCAL="${BACKUP_KEEP_LOCAL:-0}"          # 1 = keep the encrypted files in the work dir (debug)

mkdir -p "$BACKUP_STATE_DIR"
chmod 700 "$BACKUP_STATE_DIR" 2>/dev/null || true
LOG_FILE="$BACKUP_LOG"

# Alert on every failure from here on, including config errors and refusals.
STAGE="startup"
on_exit_alert() {  # <exit code>
    local rc="$1"
    [ "$rc" -eq 0 ] && return 0
    local why reason
    case "$rc" in
        2) why="config/precondition error" ;; 3) why="dump or count failed" ;;
        4) why="GUARD REFUSED (data empty or far smaller than last good backup); nothing uploaded" ;;
        5) why="encryption failed" ;; 6) why="upload failed" ;; 7) why="another backup is running" ;;
        *) why="unexpected error" ;;
    esac
    # This run's GUARD/ERROR lines only (the log is shared across runs; lines carry the PID).
    reason="$(grep -F "[$$]" "$LOG_FILE" 2>/dev/null | grep -E 'GUARD|ERROR' | sed 's/^[^]]*] //' | tail -n 4 | tr '\n' ' ' | cut -c1-600)"
    alert "backup ${BACKUP_ID:-?} FAILED, exit $rc: $why (stage: $STAGE). ${reason}"
}
trap 'on_exit_alert $?' EXIT

require_cmd docker
require_cmd gpg
require_cmd sha256sum
[ -n "$BACKUP_BUCKET" ] || die 2 "BACKUP_BUCKET is not set"
[ -n "$BACKUP_GPG_RECIPIENT" ] || die 2 "BACKUP_GPG_RECIPIENT is not set"
case "$BACKUP_PREFIX" in */) BACKUP_PREFIX="${BACKUP_PREFIX%/}" ;; esac
app_bucket="$(env_file_value "$BACKUP_APP_ENV_FILE" AWS_BUCKET)"
[ -z "$app_bucket" ] || [ "$app_bucket" != "$BACKUP_BUCKET" ] \
    || die 2 "REFUSED: BACKUP_BUCKET is the app's uploads bucket (AWS_BUCKET). Backups need their own private bucket."

# Upload credential: ONLY the dedicated put-only identity. Never fall back to whatever
# AWS_* happens to be in the environment (on prod that would be the app's uploads key).
if [ -n "${BACKUP_AWS_ACCESS_KEY_ID:-}" ]; then
    [ -n "${BACKUP_AWS_SECRET_ACCESS_KEY:-}" ] || die 2 "BACKUP_AWS_ACCESS_KEY_ID is set but BACKUP_AWS_SECRET_ACCESS_KEY is not"
    export AWS_ACCESS_KEY_ID="$BACKUP_AWS_ACCESS_KEY_ID" AWS_SECRET_ACCESS_KEY="$BACKUP_AWS_SECRET_ACCESS_KEY"
    unset AWS_SESSION_TOKEN AWS_PROFILE
elif [ -n "${BACKUP_AWS_PROFILE:-}" ]; then
    export AWS_PROFILE="$BACKUP_AWS_PROFILE"
    unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
else
    die 2 "no upload credential: set BACKUP_AWS_ACCESS_KEY_ID + BACKUP_AWS_SECRET_ACCESS_KEY (the put-only backup IAM user) or BACKUP_AWS_PROFILE"
fi
[ -z "${BACKUP_AWS_REGION:-}" ] || export AWS_REGION="$BACKUP_AWS_REGION" AWS_DEFAULT_REGION="$BACKUP_AWS_REGION"

# ── single run at a time ─────────────────────────────────────────────────────
LOCK_DIR="$BACKUP_STATE_DIR/.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    # stale lock (older than 6h) is broken, otherwise refuse
    if [ -n "$(find "$LOCK_DIR" -maxdepth 0 -mmin +360 2>/dev/null)" ]; then
        rmdir "$LOCK_DIR" 2>/dev/null || true
        mkdir "$LOCK_DIR" || die 7 "cannot take lock $LOCK_DIR"
    else
        die 7 "another backup is running (lock $LOCK_DIR)"
    fi
fi

BACKUP_ID="$(date -u +%Y%m%dT%H%M%SZ)"
DATE_PATH="$(date -u +%Y/%m/%d)"
REMOTE_DIR="$BACKUP_PREFIX/$DATE_PATH/$BACKUP_ID"
WORK="$BACKUP_WORK_DIR/$BACKUP_ID"
mkdir -p "$WORK"
chmod 700 "$WORK" "$BACKUP_WORK_DIR" 2>/dev/null || true

cleanup() {
    local rc=$?
    if [ "$BACKUP_KEEP_LOCAL" = 1 ]; then
        find "$WORK" -type f ! -name '*.gpg' -delete 2>/dev/null || true   # never keep plaintext
    else
        rm -rf "$WORK"
    fi
    [ "$rc" -eq 0 ] || rm -f "$BACKUP_STATE_DIR/.pending-counts.tsv" "$BACKUP_STATE_DIR/.pending-sizes.tsv"
    rmdir "$LOCK_DIR" 2>/dev/null || true
    if [ "$rc" -eq 0 ]; then log "backup $BACKUP_ID finished OK"; else log "backup $BACKUP_ID FAILED (exit $rc)"; fi
    on_exit_alert "$rc"
}
trap cleanup EXIT
hc_ping start

# ── preconditions ────────────────────────────────────────────────────────────
STAGE="preconditions"
container_running "$PG_CONTAINER" || die 2 "container $PG_CONTAINER is not running"
container_running "$MONGO_CONTAINER" || die 2 "container $MONGO_CONTAINER is not running"
if [ "$MONGO_DBS" = auto ]; then
    MONGO_DBS="$(mongo_list_dbs "$MONGO_CONTAINER" | tr -d '\r')" || die 3 "could not list Mongo databases"
fi
log "backup $BACKUP_ID starting -> s3://$BACKUP_BUCKET/$REMOTE_DIR/ (pg=$PG_CONTAINER/$PG_DB mongo=$MONGO_CONTAINER/[$MONGO_DBS])"
gpg --batch --list-keys "$BACKUP_GPG_RECIPIENT" >/dev/null 2>&1 \
    || die 2 "gpg public key for BACKUP_GPG_RECIPIENT is not in the keyring (GNUPGHOME=${GNUPGHOME:-~/.gnupg})"
if gpg --batch --list-secret-keys "$BACKUP_GPG_RECIPIENT" >/dev/null 2>&1; then
    log "WARNING: the PRIVATE key for the backup recipient is on this machine. On the prod box only the public key should exist."
fi

# ── 1. counts (taken just before the dumps) ─────────────────────────────────
#     (step 2b recounts after the dumps; see there)
STAGE="count"
COUNTS="$WORK/counts.tsv"
pairs=""
for db in $MONGO_DBS; do pairs="$pairs $db:$db"; done
count_all() {  # <out-file>
    pg_counts "$PG_CONTAINER" "$PG_USER" "$PG_DB" "$PG_DB" >"$1.pg" \
        || die 3 "could not count Postgres rows in $PG_DB"
    mongo_counts "$MONGO_CONTAINER" "$pairs" >"$1.mongo" \
        || die 3 "could not count Mongo documents"
    tr -d '\r' <"$1.mongo" | sort - "$1.pg" >"$1"
    rm -f "$1.pg" "$1.mongo"
}
count_all "$WORK/counts.before.tsv"
log "counted $(grep -c '^pg' "$WORK/counts.before.tsv" || true) Postgres tables, $(grep -c '^mongo' "$WORK/counts.before.tsv" || true) Mongo collections"

# ── 2. dumps ────────────────────────────────────────────────────────────────
STAGE="dump"
ARTIFACTS=()
pg_file="postgres-$PG_DB.dump"
docker exec "$PG_CONTAINER" pg_dump -U "$PG_USER" -d "$PG_DB" -Fc --no-password >"$WORK/$pg_file" \
    || die 3 "pg_dump of $PG_DB failed"
# Validate the archive is readable (catches truncated output).
docker exec -i "$PG_CONTAINER" pg_restore --list <"$WORK/$pg_file" >/dev/null \
    || die 3 "pg_dump output for $PG_DB is not a valid custom-format archive"
ARTIFACTS+=("$pg_file")

for db in $MONGO_DBS; do
    f="mongo-$db.archive.gz"
    # shellcheck disable=SC2086
    docker exec "$MONGO_CONTAINER" mongodump --quiet ${MONGO_DUMP_ARGS:-} --db="$db" --archive --gzip >"$WORK/$f" \
        || die 3 "mongodump of $db failed"
    gzip -t "$WORK/$f" 2>/dev/null || die 3 "mongodump output for $db is not valid gzip"
    ARTIFACTS+=("$f")
done

# 2b. Recount. counts.tsv = the before-counts plus a 6th column, rows_after.
# pg_dump is one snapshot taken between the two counts, and mongodump (standalone, no
# oplog) reads each collection inside that window, so on a live database the restored
# count of every object lies between rows and rows_after. restore.sh checks that range.
count_all "$WORK/counts.after.tsv"
awk -F '\t' -v OFS='\t' '
    FILENAME == ARGV[1] { a[$1 FS $2 FS $3] = $4; next }
    { k = $1 FS $2 FS $3; print $1, $2, $3, $4, $5, ((k in a) ? a[k] : 0) }' \
    "$WORK/counts.after.tsv" "$WORK/counts.before.tsv" | sort >"$COUNTS"
changed="$(awk -F '\t' '$4 != $6' "$COUNTS" | wc -l | tr -d ' ')"
[ "$changed" = 0 ] || log "$changed object(s) changed while dumping (live writes); counts.tsv records both counts"
rm -f "$WORK/counts.before.tsv" "$WORK/counts.after.tsv"

# artifact sizes for the guard
SIZES="$WORK/sizes.tsv"
: >"$SIZES"
for f in "${ARTIFACTS[@]}"; do printf 'artifact\t%s\t%s\n' "$f" "$(bytes_of "$WORK/$f")" >>"$SIZES"; done

# ── 3. GUARD ────────────────────────────────────────────────────────────────
PREV_COUNTS="$BACKUP_STATE_DIR/last-good-counts.tsv"
PREV_SIZES="$BACKUP_STATE_DIR/last-good-sizes.tsv"
PREV_ID="$(cat "$BACKUP_STATE_DIR/last-good-id" 2>/dev/null || echo none)"
[ -f "$PREV_SIZES" ] || : >"$PREV_SIZES"
STAGE="guard"

guard_fail=0
# 3a. absolute: required table exists and is non-empty
req_rows="$(awk -F '\t' -v db="$PG_DB" -v t="$BACKUP_REQUIRED_TABLE" '$1=="pg" && $2==db && $3==t {print $4}' "$COUNTS")"
if [ -z "$req_rows" ]; then
    log "GUARD: table $PG_DB.$BACKUP_REQUIRED_TABLE does not exist (empty or wrong database?)"; guard_fail=1
elif [ "$req_rows" -eq 0 ]; then
    log "GUARD: table $PG_DB.$BACKUP_REQUIRED_TABLE has 0 rows"; guard_fail=1
fi
pg_tables="$(grep -c '^pg' "$COUNTS" || true)"
[ "$pg_tables" -gt 0 ] || { log "GUARD: Postgres database $PG_DB has no tables"; guard_fail=1; }
# 3a'. absolute: the main Mongo database exists and holds documents. Catches an empty
#      Mongo data dir even on the very first run, when there is nothing to compare with.
if [ -n "$BACKUP_REQUIRED_MONGO_DB" ]; then
    mdocs="$(awk -F '\t' -v db="$BACKUP_REQUIRED_MONGO_DB" '$1=="mongo" && $2==db {n += $4; seen = 1} END {if (seen) print n}' "$COUNTS")"
    if [ -z "$mdocs" ]; then
        log "GUARD: Mongo database $BACKUP_REQUIRED_MONGO_DB does not exist or has no collections"; guard_fail=1
    elif [ "$mdocs" -eq 0 ]; then
        log "GUARD: Mongo database $BACKUP_REQUIRED_MONGO_DB has 0 documents"; guard_fail=1
    fi
fi

# 3b. relative to the last good backup
if [ "$BACKUP_FORCE" = 1 ]; then
    log "GUARD: BACKUP_FORCE=1, skipping comparison with last good backup ($PREV_ID)"
elif [ ! -s "$PREV_COUNTS" ]; then
    log "GUARD: no previous good backup recorded in $BACKUP_STATE_DIR, only absolute checks applied (first run?)"
else
    if ! awk -F '\t' \
        -v ratio="$BACKUP_MIN_RATIO" -v minrows="$BACKUP_GUARD_MIN_ROWS" -v minbytes="$BACKUP_GUARD_MIN_BYTES" \
        -v objects="$BACKUP_GUARD_OBJECTS" -v prev_id="$PREV_ID" '
        BEGIN { n = split(objects, o, " "); for (i = 1; i <= n; i++) key[o[i]] = 1; bad = 0 }
        FILENAME == ARGV[1] { pt[$1 SUBSEP $2] += $4; po[$1 ":" $2 "." $3] = $4; next }
        FILENAME == ARGV[2] { ct[$1 SUBSEP $2] += $4; co[$1 ":" $2 "." $3] = $4; next }
        FILENAME == ARGV[3] { ps[$2] = $3; next }
        FILENAME == ARGV[4] { cs[$2] = $3; next }
        END {
            for (k in pt) {
                split(k, kk, SUBSEP); c = (k in ct) ? ct[k] : 0
                if (pt[k] >= minrows && c < pt[k] * ratio) {
                    printf "GUARD: %s database %s total rows %d < %.0f%% of last good (%d, backup %s)\n", kk[1], kk[2], c, ratio*100, pt[k], prev_id; bad = 1 }
            }
            for (k in key) {
                if (!(k in po) || po[k] < 1) continue
                c = (k in co) ? co[k] : 0
                if (c < po[k] * ratio) {
                    printf "GUARD: %s has %d rows < %.0f%% of last good (%d, backup %s)\n", k, c, ratio*100, po[k], prev_id; bad = 1 }
            }
            for (f in ps) {
                c = (f in cs) ? cs[f] : 0
                if (ps[f] >= minbytes && c < ps[f] * ratio) {
                    printf "GUARD: artifact %s is %d bytes < %.0f%% of last good (%d bytes)\n", f, c, ratio*100, ps[f]; bad = 1 }
            }
            exit bad
        }' "$PREV_COUNTS" "$COUNTS" "$PREV_SIZES" "$SIZES" >"$WORK/guard.txt"; then
        while IFS= read -r l; do log "$l"; done <"$WORK/guard.txt"
        guard_fail=1
    fi
fi
if [ "$guard_fail" = 1 ]; then
    die 4 "GUARD REFUSED: data looks empty or far smaller than the last good backup ($PREV_ID). Nothing uploaded; last good backup untouched. If the drop is intentional, re-run with BACKUP_FORCE=1."
fi
log "guard passed (compared with last good backup: $PREV_ID)"
# Staged for step 7; promoted to last-good only after a successful upload.
cp "$COUNTS" "$BACKUP_STATE_DIR/.pending-counts.tsv"
cp "$SIZES" "$BACKUP_STATE_DIR/.pending-sizes.tsv"

# ── 4. manifest + checksums ─────────────────────────────────────────────────
STAGE="manifest"
( cd "$WORK" && sha256sum "${ARTIFACTS[@]}" counts.tsv >SHA256SUMS )

{
    printf '{\n  "format": 1,\n  "backup_id": "%s",\n  "created_at": "%s",\n  "host": "%s",\n' \
        "$BACKUP_ID" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(hostname)"
    printf '  "remote_dir": "%s",\n  "previous_good_backup_id": "%s",\n' "$REMOTE_DIR" "$PREV_ID"
    printf '  "guard": {"min_ratio": %s, "required_table": "%s", "required_mongo_db": "%s", "forced": %s},\n' \
        "$BACKUP_MIN_RATIO" "$BACKUP_REQUIRED_TABLE" "$BACKUP_REQUIRED_MONGO_DB" "$([ "$BACKUP_FORCE" = 1 ] && echo true || echo false)"
    printf '  "source": {"postgres": {"container": "%s", "database": "%s"}, "mongo": {"container": "%s", "databases": [%s]}},\n' \
        "$PG_CONTAINER" "$PG_DB" "$MONGO_CONTAINER" "$(for d in $MONGO_DBS; do printf '"%s",' "$d"; done | sed 's/,$//')"
    printf '  "artifacts": [\n'
    i=0
    for f in "${ARTIFACTS[@]}" counts.tsv; do
        i=$((i + 1)); sep=","; [ "$i" -eq $((${#ARTIFACTS[@]} + 1)) ] && sep=""
        printf '    {"file": "%s.gpg", "plain_bytes": %s, "plain_sha256": "%s"}%s\n' \
            "$f" "$(bytes_of "$WORK/$f")" "$(sha256_of "$WORK/$f")" "$sep"
    done
    printf '  ],\n'
    awk -F '\t' '
        function esc(s) { gsub(/\\/, "\\\\", s); gsub(/"/, "\\\"", s); return s }
        { kind[NR] = $1; db[NR] = $2; obj[NR] = $3; rows[NR] = $4; bytes[NR] = $5; after[NR] = $6 }
        END {
            for (pass = 1; pass <= 2; pass++) {
                k = (pass == 1) ? "pg" : "mongo"
                printf "  \"%s\": {", (pass == 1) ? "postgres" : "mongo"
                cur = ""; firstdb = 1; tot = 0
                for (i = 1; i <= NR; i++) {
                    if (kind[i] != k) continue
                    if (db[i] != cur) {
                        if (cur != "") printf "}, \"total_rows\": %d}", tot
                        printf "%s\n    \"%s\": {\"objects\": {", (firstdb ? "" : ","), esc(db[i])
                        cur = db[i]; firstdb = 0; tot = 0; firstobj = 1
                    }
                    printf "%s\"%s\": {\"rows\": %d, \"rows_after\": %d, \"bytes\": %d}", (firstobj ? "" : ", "), esc(obj[i]), rows[i], after[i], bytes[i]
                    firstobj = 0; tot += rows[i]
                }
                if (cur != "") printf "}, \"total_rows\": %d}\n  ", tot
                printf "}%s\n", (pass == 1) ? "," : ""
            }
        }' "$COUNTS"
    printf '}\n'
} >"$WORK/manifest.json"

# ── 5. encrypt ──────────────────────────────────────────────────────────────
STAGE="encrypt"
UPLOAD=("${ARTIFACTS[@]}" counts.tsv SHA256SUMS manifest.json)
for f in "${UPLOAD[@]}"; do
    gpg --batch --yes --quiet --trust-model always --compress-algo none --auto-key-locate local \
        --encrypt --recipient "$BACKUP_GPG_RECIPIENT" --output "$WORK/$f.gpg" "$WORK/$f" \
        || die 5 "gpg encryption of $f failed"
    [ -s "$WORK/$f.gpg" ] || die 5 "encrypted $f is empty"
    rm -f "$WORK/$f"   # plaintext gone as soon as it is encrypted
done
log "encrypted ${#UPLOAD[@]} files for recipient $BACKUP_GPG_RECIPIENT"

# ── 6. upload (put-only; manifest last = completion marker) ─────────────────
STAGE="upload"
S3_ENDPOINT="$BACKUP_S3_ENDPOINT"
export S3_ENDPOINT
AWS_RUN_MOUNTS="$WORK:/work:ro"
export AWS_RUN_MOUNTS
# Two calls: every part, then the manifest on its own. A set without manifest.json.gpg
# is incomplete, and restore.sh refuses it.
aws_run s3 cp --recursive --only-show-errors --no-progress \
    --exclude '*' --include '*.gpg' --exclude 'manifest.json.gpg' \
    /work/ "s3://$BACKUP_BUCKET/$REMOTE_DIR/" \
    || die 6 "upload of the backup parts failed"
aws_run s3 cp --only-show-errors --no-progress /work/manifest.json.gpg "s3://$BACKUP_BUCKET/$REMOTE_DIR/manifest.json.gpg" \
    || die 6 "upload of manifest.json.gpg failed"
log "uploaded ${#UPLOAD[@]} objects to s3://$BACKUP_BUCKET/$REMOTE_DIR/"

# ── 7. advance the last-good state (only now) ───────────────────────────────
cp "$WORK/guard.txt" "$BACKUP_STATE_DIR/last-guard.txt" 2>/dev/null || true
mv -f "$BACKUP_STATE_DIR/.pending-counts.tsv" "$PREV_COUNTS" 2>/dev/null || true
mv -f "$BACKUP_STATE_DIR/.pending-sizes.tsv" "$PREV_SIZES" 2>/dev/null || true
printf '%s\n' "$BACKUP_ID" >"$BACKUP_STATE_DIR/last-good-id"
printf '%s\n' "$REMOTE_DIR" >"$BACKUP_STATE_DIR/last-good-remote"
STAGE="done"
hc_ping ok "backup $BACKUP_ID ok: ${#UPLOAD[@]} objects to s3://$BACKUP_BUCKET/$REMOTE_DIR/"
echo "BACKUP_ID=$BACKUP_ID"
echo "REMOTE=s3://$BACKUP_BUCKET/$REMOTE_DIR/"
