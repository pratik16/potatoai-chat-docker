#!/usr/bin/env bash
# Restore a PotatoAIHub backup into FRESH databases and prove it matches its manifest.
#
#   restore.sh --target localtest --backup 20261120T153000Z [--cleanup]
#   restore.sh --target localtest --latest
#   restore.sh --target localtest --from-dir ./downloaded-backup
#   restore.sh --i-know-this-is-prod --backup <id>     # restores into NEW restore_* DBs on that host
#
# What it does: download the dated set (*.gpg) -> decrypt with the owner's PRIVATE key
# (GNUPGHOME) -> verify SHA256SUMS -> pg_restore into a new database and mongorestore
# into new databases named restore_<id>[_<db>] -> recount every table/collection ->
# compare with the manifest counts.
#
# It NEVER overwrites an existing database: every target name starts with "restore_"
# and must not exist yet. Swapping a restored copy into live use is a deliberate
# manual step (see README.md), not something this script does.
#
# Exit codes: 0 restored and every count matches   2 usage / refused   3 download or
# decrypt failed   4 checksum mismatch   5 restore failed   6 counts do not match
{ set +x; } 2>/dev/null   # xtrace would print credential values
set -Eeuo pipefail
umask 077

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

TARGET=""; BACKUP_ID=""; FROM_DIR=""; LATEST=0; CLEANUP=0; KEEP_WORK=0
while [ $# -gt 0 ]; do
    case "$1" in
        --target) TARGET="${2:-}"; shift 2 ;;
        --i-know-this-is-prod) TARGET="prod"; shift ;;
        --backup) BACKUP_ID="${2:-}"; shift 2 ;;
        --latest) LATEST=1; shift ;;
        --from-dir) FROM_DIR="${2:-}"; shift 2 ;;
        --cleanup) CLEANUP=1; shift ;;
        --keep-workdir) KEEP_WORK=1; shift ;;
        -h|--help) usage ;;
        *) echo "unknown argument: $1" >&2; usage ;;
    esac
done

BACKUP_BUCKET="${BACKUP_BUCKET:-}"
BACKUP_PREFIX="${BACKUP_PREFIX:-potatoaihub}"; BACKUP_PREFIX="${BACKUP_PREFIX%/}"
S3_ENDPOINT="${BACKUP_S3_ENDPOINT:-}"; export S3_ENDPOINT
RESTORE_PG_CONTAINER="${RESTORE_PG_CONTAINER:-potatoai_postgres}"
RESTORE_MONGO_CONTAINER="${RESTORE_MONGO_CONTAINER:-potatoai_mongodb}"
RESTORE_LOCALTEST_NETWORK="${RESTORE_LOCALTEST_NETWORK:-potatoai_localtest_internal}"
# A restored count must lie between the manifest's rows (counted before the dump) and
# rows_after (counted after it); on a quiet database both are equal. The tolerances
# widen that range further and default to 0 (no slack).
RESTORE_TOLERANCE_PCT="${RESTORE_TOLERANCE_PCT:-0}"
RESTORE_TOLERANCE_ROWS="${RESTORE_TOLERANCE_ROWS:-0}"
RESTORE_LOG="${RESTORE_LOG:-}"
[ -n "$RESTORE_LOG" ] && LOG_FILE="$RESTORE_LOG"

require_cmd docker
require_cmd gpg
require_cmd sha256sum

# ── refuse anything that could be prod unless explicitly acknowledged ───────
case "$TARGET" in
    localtest)
        for c in "$RESTORE_PG_CONTAINER" "$RESTORE_MONGO_CONTAINER"; do
            container_running "$c" || die 2 "target container $c is not running"
            nets="$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$c")"
            case " $nets " in
                *" $RESTORE_LOCALTEST_NETWORK "*) ;;
                *) die 2 "REFUSED: $c is not attached to $RESTORE_LOCALTEST_NETWORK, so it does not look like the localtest stack. If you really mean this host's real databases, use --i-know-this-is-prod." ;;
            esac
        done
        ;;
    prod)
        log "WARNING: --i-know-this-is-prod given. Restoring into NEW restore_* databases on $(hostname); nothing existing is overwritten."
        for c in "$RESTORE_PG_CONTAINER" "$RESTORE_MONGO_CONTAINER"; do
            container_running "$c" || die 2 "target container $c is not running"
        done
        ;;
    "") die 2 "REFUSED: no target. Pass --target localtest (the local test stack) or, deliberately, --i-know-this-is-prod." ;;
    *) die 2 "REFUSED: unknown --target '$TARGET' (only 'localtest' is accepted; prod needs --i-know-this-is-prod)" ;;
esac

if [ -z "$FROM_DIR" ]; then
    [ -n "$BACKUP_BUCKET" ] || die 2 "BACKUP_BUCKET is not set"
    [ -n "$BACKUP_ID" ] || [ "$LATEST" = 1 ] || die 2 "pass --backup <id>, --latest or --from-dir <dir>"
fi
RESTORE_PG_USER="${RESTORE_PG_USER:-$(docker exec "$RESTORE_PG_CONTAINER" printenv POSTGRES_USER 2>/dev/null || echo postgres)}"

WORK="${RESTORE_WORK_DIR:-$(mktemp -d "${TMPDIR:-/tmp}/potatoai-restore.XXXXXX")}"
mkdir -p "$WORK"; chmod 700 "$WORK" 2>/dev/null || true
cleanup() {
    local rc=$?
    if [ "$KEEP_WORK" = 1 ]; then
        find "$WORK" -type f ! -name '*.gpg' -delete 2>/dev/null || true
        log "kept encrypted files in $WORK (plaintext removed)"
    else
        rm -rf "$WORK"
    fi
    exit "$rc"
}
trap cleanup EXIT

# ── 1. fetch ────────────────────────────────────────────────────────────────
if [ -n "$FROM_DIR" ]; then
    cp "$FROM_DIR"/*.gpg "$WORK"/ || die 3 "no *.gpg files in $FROM_DIR"
else
    if [ "$LATEST" = 1 ]; then
        latest="$(aws_run s3 ls --recursive "s3://$BACKUP_BUCKET/$BACKUP_PREFIX/" \
            | awk '{print $4}' | grep '/manifest\.json\.gpg$' | sort | tail -n 1)" \
            || die 3 "could not list s3://$BACKUP_BUCKET/$BACKUP_PREFIX/ (the reader credential needs s3:ListBucket)"
        [ -n "$latest" ] || die 3 "no complete backup (manifest.json.gpg) under s3://$BACKUP_BUCKET/$BACKUP_PREFIX/"
        BACKUP_ID="$(basename "$(dirname "$latest")")"
    fi
    case "$BACKUP_ID" in
        [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z) ;;
        *) die 2 "backup id '$BACKUP_ID' is not of the form YYYYMMDDTHHMMSSZ" ;;
    esac
    remote="$BACKUP_PREFIX/${BACKUP_ID:0:4}/${BACKUP_ID:4:2}/${BACKUP_ID:6:2}/$BACKUP_ID"
    log "downloading s3://$BACKUP_BUCKET/$remote/"
    AWS_RUN_MOUNTS="$WORK:/work" aws_run s3 cp --recursive --only-show-errors --no-progress \
        "s3://$BACKUP_BUCKET/$remote/" /work/ || die 3 "download failed"
fi
[ -f "$WORK/manifest.json.gpg" ] || die 3 "manifest.json.gpg missing: the backup set is incomplete (manifest is uploaded last)"

# ── 2. decrypt + verify ─────────────────────────────────────────────────────
for enc in "$WORK"/*.gpg; do
    gpg --yes --quiet --decrypt --output "${enc%.gpg}" "$enc" 2>>"$WORK/gpg.err" \
        || { cat "$WORK/gpg.err" >&2; die 3 "cannot decrypt $(basename "$enc") (is the owner's private key in GNUPGHOME=${GNUPGHOME:-~/.gnupg}?)"; }
done
( cd "$WORK" && sha256sum -c --quiet SHA256SUMS ) || die 4 "checksum mismatch after decryption"
MANIFEST_ID="$(sed -n 's/.*"backup_id": "\([^"]*\)".*/\1/p' "$WORK/manifest.json" | head -n 1)"
[ -n "$BACKUP_ID" ] || BACKUP_ID="$MANIFEST_ID"
[ "$MANIFEST_ID" = "$BACKUP_ID" ] || die 4 "manifest backup_id $MANIFEST_ID does not match requested $BACKUP_ID"
log "decrypted and verified backup $BACKUP_ID ($(grep -c . "$WORK/counts.tsv") objects in manifest counts)"

ID_LC="$(printf '%s' "$BACKUP_ID" | tr 'A-Z' 'a-z')"
PG_TARGET="restore_${ID_LC}"
RESTORED_PG=""; RESTORED_MONGO=""

pg_exists() {
    printf "SELECT 1 FROM pg_database WHERE datname = '%s';\n" "$1" \
        | docker exec -i "$RESTORE_PG_CONTAINER" psql -X -U "$RESTORE_PG_USER" -d postgres -tA | grep -q 1
}
mongo_exists() {
    docker exec -e BK_DB="$1" "$RESTORE_MONGO_CONTAINER" mongosh --quiet \
        --eval 'print(db.getMongo().getDBNames().includes(process.env.BK_DB) ? "yes" : "no")' | grep -q yes
}

# ── 3. restore Postgres ─────────────────────────────────────────────────────
pg_dump_file="$(ls "$WORK"/postgres-*.dump 2>/dev/null | head -n 1)"
[ -n "$pg_dump_file" ] || die 5 "no postgres-*.dump in the backup"
PG_SRC="$(basename "$pg_dump_file" .dump)"; PG_SRC="${PG_SRC#postgres-}"
pg_exists "$PG_TARGET" && die 2 "REFUSED: database $PG_TARGET already exists; drop it or restore a different backup"
log "restoring Postgres $PG_SRC -> $PG_TARGET in $RESTORE_PG_CONTAINER"
printf 'CREATE DATABASE "%s";\n' "$PG_TARGET" \
    | docker exec -i "$RESTORE_PG_CONTAINER" psql -X -v ON_ERROR_STOP=1 -U "$RESTORE_PG_USER" -d postgres -q \
    || die 5 "cannot create $PG_TARGET"
RESTORED_PG="$PG_TARGET"
if ! docker exec -i "$RESTORE_PG_CONTAINER" pg_restore -U "$RESTORE_PG_USER" -d "$PG_TARGET" \
        --no-owner --no-privileges --exit-on-error <"$pg_dump_file" 2>"$WORK/pg_restore.err"; then
    cat "$WORK/pg_restore.err" >&2
    die 5 "pg_restore into $PG_TARGET failed (database left in place for inspection)"
fi

# ── 4. restore Mongo ────────────────────────────────────────────────────────
pairs=""
for f in "$WORK"/mongo-*.archive.gz; do
    [ -e "$f" ] || continue
    src="$(basename "$f" .archive.gz)"; src="${src#mongo-}"
    dst="$(printf '%s_%s' "$PG_TARGET" "$src" | cut -c1-63)"
    mongo_exists "$dst" && die 2 "REFUSED: Mongo database $dst already exists"
    log "restoring Mongo $src -> $dst in $RESTORE_MONGO_CONTAINER"
    docker exec -i "$RESTORE_MONGO_CONTAINER" mongorestore --quiet --archive --gzip \
        --nsInclude="$src.*" --nsFrom="$src.*" --nsTo="$dst.*" <"$f" \
        || die 5 "mongorestore of $src failed"
    pairs="$pairs $src:$dst"
    RESTORED_MONGO="$RESTORED_MONGO $dst"
done

# ── 5. recount and compare ──────────────────────────────────────────────────
{
    pg_counts "$RESTORE_PG_CONTAINER" "$RESTORE_PG_USER" "$PG_TARGET" "$PG_SRC"
    mongo_counts "$RESTORE_MONGO_CONTAINER" "$pairs"
} | sort >"$WORK/restored-counts.tsv"

if awk -F '\t' -v tol="$RESTORE_TOLERANCE_PCT" -v tolrows="$RESTORE_TOLERANCE_ROWS" '
    FILENAME == ARGV[1] {
        k = $1 "\t" $2 "\t" $3; b = $4 + 0; m[k] = b
        a = (NF >= 6 && $6 != "") ? $6 + 0 : b      # sets written before rows_after existed
        lo[k] = (a < b) ? a : b; hi[k] = (a > b) ? a : b; next }
    { r[$1 "\t" $2 "\t" $3] = $4 + 0 }
    END {
        bad = 0; ok = 0; inrange = 0
        for (k in m) {
            if (!(k in r)) { printf "MISSING   %s (manifest %d)\n", k, m[k]; bad++; continue }
            if (r[k] == m[k] && lo[k] == hi[k]) { ok++; continue }
            if (r[k] >= lo[k] && r[k] <= hi[k]) { inrange++; ok++; continue }
            d = (r[k] < lo[k]) ? lo[k] - r[k] : r[k] - hi[k]
            slack = hi[k] * tol / 100; if (tolrows > slack) slack = tolrows
            if (d <= slack) { printf "WITHIN-TOL %s manifest=%d..%d restored=%d\n", k, lo[k], hi[k], r[k]; ok++ }
            else { printf "MISMATCH  %s manifest=%d..%d restored=%d\n", k, lo[k], hi[k], r[k]; bad++ }
        }
        if (inrange) printf "%d object(s) changed during the dump; restored count is inside the before/after range\n", inrange
        for (k in r) if (!(k in m)) { printf "EXTRA     %s restored=%d\n", k, r[k]; bad++ }
        printf "compared %d objects: %d match, %d differ\n", ok + bad, ok, bad
        exit (bad > 0)
    }' "$WORK/counts.tsv" "$WORK/restored-counts.tsv" >"$WORK/compare.txt"; then
    match=1
else
    match=0
fi
while IFS= read -r l; do log "$l"; done <"$WORK/compare.txt"

# ── 6. cleanup restored copies (drills) ─────────────────────────────────────
if [ "$CLEANUP" = 1 ]; then
    printf 'DROP DATABASE IF EXISTS "%s" WITH (FORCE);\n' "$PG_TARGET" \
        | docker exec -i "$RESTORE_PG_CONTAINER" psql -X -U "$RESTORE_PG_USER" -d postgres -q
    for d in $RESTORED_MONGO; do
        case "$d" in restore_*) docker exec -e BK_DB="$d" "$RESTORE_MONGO_CONTAINER" mongosh --quiet \
            --eval 'db.getSiblingDB(process.env.BK_DB).dropDatabase()' >/dev/null ;; esac
    done
    log "dropped restored databases ($PG_TARGET$RESTORED_MONGO)"
else
    log "restored copies left in place: Postgres $PG_TARGET; Mongo$RESTORED_MONGO"
fi

if [ "$match" = 1 ]; then
    log "RESTORE OK: backup $BACKUP_ID restored and every table/collection count matches the manifest"
    exit 0
fi
die 6 "RESTORE COUNTS DO NOT MATCH the manifest for backup $BACKUP_ID (see above)"
