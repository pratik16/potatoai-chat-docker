#!/usr/bin/env bash
# T14: backup + restore drill against the LOCALTEST stack. Never touches prod.
#
#   bash docker/localtest/tests/backup_drill.sh          (Git Bash or Linux; localtest must be up)
#   KEEP=1 bash docker/localtest/tests/backup_drill.sh   keep temp dir and drill objects
#
# 0. safety: records the Id + StartedAt of potatoai_postgres / potatoai_mongodb and checks
#    at the end that neither was restarted or recreated; the localtest users table must
#    not shrink. The drill never stops, recreates or empties them.
# 1. throwaway gpg keypair in a temp GNUPGHOME ("owner"); only the PUBLIC key is
#    imported into a second GNUPGHOME ("box"), exactly like prod
# 2. adds rows (API signups + a chat turn, 200 Mongo docs)
# 3. backup.sh against potatoai_localtest (Postgres) and potatoai_localtest* (Mongo),
#    reading its put-only "backupwriter" credential from a BACKUP_ENV_FILE (the prod
#    path) and uploading to SeaweedFS bucket localtest-backups
# 4. proves: objects are encrypted, the writer cannot list or read, anonymous cannot
#    read, the box keyring cannot decrypt, the manifest has per-object counts
# 5. restore.sh (owner key) into fresh restore_* DBs: every count matches the manifest
# 6. restore refusals: no --target, and a target that is not on the localtest network
# 7. guard: a second normal run passes against the first; then an EMPTY Postgres and an
#    EMPTY Mongo are refused with exit 4. "Empty" = the drill's OWN throwaway
#    containers (label potatoai.drill=backup, --network none, same DB names), never
#    the localtest ones. Nothing is uploaded and the last-good state is untouched,
#    even with BACKUP_FORCE=1 for the empty-users case.
# 8. config refusals: no upload credential, BACKUP_BUCKET == the app's AWS_BUCKET, lock held
# 9. alerting: healthcheck start/ok/fail pings and the failure webhook reach a loopback
#    sink (hook_receiver.py); no credential or webhook token appears in any output
# Cleanup (always, even on failure): drill containers + their anonymous volumes, the
# drill's restore_* databases, the backup_drill collection, drill objects in the bucket.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCKER_DIR="$(cd "$HERE/../.." && pwd)"
BK="$DOCKER_DIR/backup"
# shellcheck source=../../backup/lib.sh
. "$BK/lib.sh"

RUN="$(date -u +%Y%m%d%H%M%S)"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/potatoai-drill.XXXXXX")"
OWNER_GPG="$TMP/owner-gnupg"; BOX_GPG="$TMP/box-gnupg"
mkdir -p "$OWNER_GPG" "$BOX_GPG"; chmod 700 "$OWNER_GPG" "$BOX_GPG"
RECIPIENT="backup-drill@localtest.dev"
BUCKET="localtest-backups"
PREFIX="drill-$RUN"
ENDPOINT="http://127.0.0.1:9000"
EMPTY_PG="potatoai_drill_emptypg"; EMPTY_MONGO="potatoai_drill_emptymongo"
DRILL_LABEL="potatoai.drill=backup"
PROTECTED="potatoai_postgres potatoai_mongodb"
MONGO_LT="potatoai_localtest potatoai_localtest_communication potatoai_localtest_interview_prep potatoai_localtest_remote_listen"
API="http://localhost:8000/api"
HOOK_TOKEN="hooktoken${RUN}x${RANDOM}${RANDOM}"   # stands in for the secret in a real ping URL
ALL_OUT="$TMP/all-output.txt"; : >"$ALL_OUT"
DRILL_IDS=""
PY="$(command -v python3 || command -v python || true)"
HOOK_PID=""
declare -A PROTECTED_STATE=()
SAFETY_RECORDED=0

passes=0; fails=0
pass() { passes=$((passes + 1)); printf 'PASS %s\n' "$*"; }
fail() { fails=$((fails + 1)); printf 'FAIL %s\n' "$*"; }
expect() { local name="$1" want="$2" got="$3"; if [ "$got" = "$want" ]; then pass "$name"; else fail "$name (expected $want, got $got)"; fi; }

PG_USER_LT="$(docker exec potatoai_postgres printenv POSTGRES_USER 2>/dev/null | tr -d '\r')"
psql_lt() { docker exec -i potatoai_postgres psql -X -U "$PG_USER_LT" -d "$1" -tA | tr -d '\r'; }

# Remove a drill container only if it carries the drill label (never anything else).
rm_drill_container() {
    local c="$1" lbl
    lbl="$(docker inspect -f '{{index .Config.Labels "potatoai.drill"}}' "$c" 2>/dev/null | tr -d '\r')" || return 0
    if [ "$lbl" = backup ]; then docker rm -f -v "$c" >/dev/null 2>&1 || true
    else echo "NOT removing $c: it exists but is not a drill container"; return 1; fi
}

finish() {
    echo
    echo "== cleanup"
    if [ -n "$HOOK_PID" ]; then
        curl -s -o /dev/null --max-time 3 "http://127.0.0.1:$(cat "$TMP/hook.port" 2>/dev/null)/__quit" || true
        kill "$HOOK_PID" 2>/dev/null || true
    fi
    rm_drill_container "$EMPTY_PG"; rm_drill_container "$EMPTY_MONGO"
    for id in $DRILL_IDS; do
        lc="$(printf '%s' "$id" | tr 'A-Z' 'a-z')"
        printf 'DROP DATABASE IF EXISTS "restore_%s" WITH (FORCE);\n' "$lc" | psql_lt postgres >/dev/null 2>&1
        docker exec -e BK_PFX="restore_${lc}_" potatoai_mongodb mongosh --quiet --eval \
            'db.getMongo().getDBNames().filter(n => n.startsWith(process.env.BK_PFX)).forEach(n => db.getSiblingDB(n).dropDatabase())' >/dev/null 2>&1
    done
    docker exec potatoai_mongodb mongosh --quiet --eval \
        'db.getSiblingDB("potatoai_localtest_communication").backup_drill.drop()' >/dev/null 2>&1
    left_pg="$(echo "SELECT count(*) FROM pg_database WHERE datname LIKE 'restore\_%';" | psql_lt postgres)"
    left_mongo="$(docker exec potatoai_mongodb mongosh --quiet --eval 'print(db.getMongo().getDBNames().filter(n => n.startsWith("restore_")).length)' | tr -d '\r')"
    expect "cleanup: no restore_* databases left (Postgres)" 0 "$left_pg"
    expect "cleanup: no restore_* databases left (Mongo)" 0 "$left_mongo"
    left_c="$(docker ps -a --filter "label=$DRILL_LABEL" -q | wc -l | tr -d ' ')"
    expect "cleanup: no drill containers left" 0 "$left_c"
    [ "$SAFETY_RECORDED" = 1 ] && for c in $PROTECTED; do
        now="$(docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$c" 2>/dev/null | tr -d '\r')"
        expect "safety: $c was not restarted or recreated" "${PROTECTED_STATE[$c]:-unset}" "$now"
    done
    if [ "$SAFETY_RECORDED" = 1 ]; then
        users_end="$(echo 'SELECT count(*) FROM users;' | psql_lt potatoai_localtest)"
        [ "${users_end:-0}" -ge "${USERS_START:-0}" ] && pass "safety: potatoai_localtest.users not emptied ($USERS_START -> $users_end)" \
            || fail "safety: potatoai_localtest.users shrank ($USERS_START -> $users_end)"
    fi
    if [ "${KEEP:-0}" != 1 ]; then
        as_owner aws_run s3 rm --recursive --only-show-errors "s3://$BUCKET/$PREFIX/" >/dev/null 2>&1 || true
        gpgconf --homedir "$OWNER_GPG" --kill all >/dev/null 2>&1 || true
        gpgconf --homedir "$BOX_GPG" --kill all >/dev/null 2>&1 || true
        rm -rf "$TMP"
    else
        echo "kept: $TMP and s3://$BUCKET/$PREFIX/"
    fi
    echo
    echo "backup drill: $passes passed, $fails failed"
    [ "$fails" -eq 0 ]
}
trap 'finish; exit $?' EXIT

# Credentials: put-only writer (box) vs owner (read/list/delete). Local-only values from
# localtest/seaweedfs/s3.json, never real AWS.
as_writer() { AWS_PROFILE= AWS_ACCESS_KEY_ID=backupwriter AWS_SECRET_ACCESS_KEY=backupwriter-secret \
    AWS_REGION=us-east-1 S3_ENDPOINT="$ENDPOINT" "$@"; }
as_owner()  { AWS_PROFILE= AWS_ACCESS_KEY_ID=localtest AWS_SECRET_ACCESS_KEY=localtest-secret \
    AWS_REGION=us-east-1 S3_ENDPOINT="$ENDPOINT" "$@"; }

count_objects() { as_owner aws_run s3 ls --recursive "s3://$BUCKET/$PREFIX/" 2>/dev/null | grep -c '\.gpg$' || true; }

# backup.sh exactly as cron runs it on prod: no AWS_* in the environment, the writer
# credential and alert URLs come from BACKUP_ENV_FILE. Extra NAME=value args override.
run_backup() {
    env -u AWS_PROFILE -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN \
        BACKUP_ENV_FILE="$TMP/backup.env" BACKUP_APP_ENV_FILE="$TMP/app.env" \
        BACKUP_BUCKET="$BUCKET" BACKUP_PREFIX="$PREFIX" BACKUP_S3_ENDPOINT="$ENDPOINT" \
        BACKUP_GPG_RECIPIENT="$RECIPIENT" GNUPGHOME="$BOX_GPG" \
        BACKUP_STATE_DIR="$TMP/state" BACKUP_LOG="$TMP/backup.log" \
        PG_CONTAINER=potatoai_postgres PG_USER="$PG_USER_LT" PG_DB=potatoai_localtest \
        MONGO_CONTAINER=potatoai_mongodb MONGO_DBS="$MONGO_LT" \
        "$@" bash "$BK/backup.sh" >"$TMP/backup.out" 2>"$TMP/backup.err"
    local rc=$?
    cat "$TMP/backup.out" "$TMP/backup.err" >>"$ALL_OUT"
    return "$rc"
}

run_restore() {
    env AWS_PROFILE= AWS_ACCESS_KEY_ID=localtest AWS_SECRET_ACCESS_KEY=localtest-secret AWS_REGION=us-east-1 \
        BACKUP_BUCKET="$BUCKET" BACKUP_PREFIX="$PREFIX" BACKUP_S3_ENDPOINT="$ENDPOINT" GNUPGHOME="$OWNER_GPG" \
        bash "$BK/restore.sh" "$@" >"$TMP/restore.out" 2>&1
    local rc=$?
    cat "$TMP/restore.out" >>"$ALL_OUT"
    return "$rc"
}

echo "== preconditions"
docker network inspect potatoai_localtest_internal >/dev/null 2>&1 || { echo "localtest is not running (run docker/localtest/up.ps1)"; exit 2; }
for c in potatoai_postgres potatoai_mongodb potatoai_seaweedfs potatoai_nginx; do
    container_running "$c" || { echo "$c not running"; exit 2; }
done
[ -n "$PY" ] || { echo "python is required for the alert sink and the manifest JSON check"; exit 2; }

echo "== 0. safety"
for c in $PROTECTED; do PROTECTED_STATE[$c]="$(docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$c" | tr -d '\r')"; done
for c in "$EMPTY_PG" "$EMPTY_MONGO"; do
    case " $PROTECTED " in *" $c "*) echo "drill container name collides with $c"; exit 2 ;; esac
    rm_drill_container "$c" || exit 2     # leftover from an aborted run, label-checked
done
USERS_START="$(echo 'SELECT count(*) FROM users;' | psql_lt potatoai_localtest)"
SAFETY_RECORDED=1
pass "recorded state of $PROTECTED (users=$USERS_START); drill containers are separate, labelled $DRILL_LABEL"

echo "== 1. throwaway gpg keypair (owner) + public key only on the 'box'"
gpg --homedir "$OWNER_GPG" --batch --passphrase '' --quick-gen-key "PotatoAIHub Backup Drill <$RECIPIENT>" rsa3072 cert never >/dev/null 2>&1
FPR="$(gpg --homedir "$OWNER_GPG" --with-colons --list-keys "$RECIPIENT" 2>/dev/null | awk -F: '/^fpr/ {print $10; exit}')"
gpg --homedir "$OWNER_GPG" --batch --passphrase '' --quick-add-key "$FPR" rsa3072 encr never >/dev/null 2>&1
gpg --homedir "$OWNER_GPG" --armor --export "$RECIPIENT" >"$TMP/backup-public.asc"
gpg --homedir "$BOX_GPG" --batch --import "$TMP/backup-public.asc" >/dev/null 2>&1
if gpg --homedir "$BOX_GPG" --list-keys "$RECIPIENT" >/dev/null 2>&1 && ! gpg --homedir "$BOX_GPG" --list-secret-keys "$RECIPIENT" >/dev/null 2>&1; then
    pass "box keyring has the public key and NO private key"
else
    fail "box keyring setup"; exit 1
fi

# Alert sink + the box's env file (what ~/potatoaihub/backup.env holds on prod).
"$PY" -I "$(hostpath "$HERE/hook_receiver.py")" "$(hostpath "$TMP/hook.port")" "$(hostpath "$TMP/hook.log")" &
HOOK_PID=$!
for i in $(seq 1 50); do [ -s "$TMP/hook.port" ] && break; sleep 0.2; done
HOOK_PORT="$(cat "$TMP/hook.port" 2>/dev/null)"
[ -n "$HOOK_PORT" ] || { fail "alert sink did not start"; exit 1; }
: >"$TMP/hook.log"
cat >"$TMP/backup.env" <<EOF
# drill copy of ~/potatoaihub/backup.env (local SeaweedFS identity, not AWS)
BACKUP_AWS_ACCESS_KEY_ID=backupwriter
BACKUP_AWS_SECRET_ACCESS_KEY="backupwriter-secret"
BACKUP_AWS_REGION=us-east-1
BACKUP_HEALTHCHECK_URL=http://127.0.0.1:$HOOK_PORT/hc/$HOOK_TOKEN
BACKUP_ALERT_WEBHOOK_URL='http://127.0.0.1:$HOOK_PORT/hook/$HOOK_TOKEN'
EOF
chmod 600 "$TMP/backup.env"
printf 'AWS_BUCKET=potatoai-localtest\n' >"$TMP/app.env"

echo "== 2. add rows to localtest"
for i in 1 2 3; do
    curl -s -o /dev/null -X POST -H 'Content-Type: application/json' -H 'Accept: application/json' \
        -d "{\"email\":\"drill-$RUN-$i@localtest.dev\",\"password\":\"Admin@321\",\"password_confirmation\":\"Admin@321\"}" \
        "$API/auth/users/register"
done
TOKEN="$(curl -s -X POST -H 'Content-Type: application/json' -H 'Accept: application/json' \
    -d '{"email":"tester@localtest.dev","password":"Admin@321"}' "$API/auth/login" | sed -n 's/.*"token":"\([^"]*\)".*/\1/p')"
CHAT="$(curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -H 'Accept: application/json' \
    -d '{"title":"backup drill"}' "$API/chats" | sed -n 's/.*"id":"\([^"]*\)".*/\1/p')"
curl -s -o /dev/null -N -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -H 'Accept: text/event-stream' \
    -d '{"content":"backup drill message"}' "$API/chats/$CHAT/messages"
docker exec potatoai_mongodb mongosh --quiet --eval \
    'const d = db.getSiblingDB("potatoai_localtest_communication"); const docs = []; for (let i = 0; i < 200; i++) docs.push({ n: i, drill: true, at: new Date() }); d.backup_drill.insertMany(docs); print(d.backup_drill.countDocuments({}))' >/dev/null
users_now="$(echo 'SELECT count(*) FROM users;' | psql_lt potatoai_localtest)"
[ -n "$TOKEN" ] && [ -n "$CHAT" ] && [ "${users_now:-0}" -ge 6 ] && pass "seeded drill rows (users=$users_now, chat $CHAT, 200 docs)" || fail "seeding drill rows"

echo "== 3. backup.sh (put-only writer from BACKUP_ENV_FILE, box keyring)"
run_backup; rc=$?
expect "backup.sh exit code" 0 "$rc"
BACKUP_ID="$(sed -n 's/^BACKUP_ID=//p' "$TMP/backup.out" | tr -d '\r')"
[ -n "$BACKUP_ID" ] && pass "backup id $BACKUP_ID" || { fail "no BACKUP_ID"; cat "$TMP/backup.err"; exit 1; }
DRILL_IDS="$DRILL_IDS $BACKUP_ID"
grep -q 'loaded 5 setting(s) from' "$TMP/backup.err" && pass "credential + alert URLs read from BACKUP_ENV_FILE (5 settings)" || fail "BACKUP_ENV_FILE not loaded"
n_objects="$(count_objects)"
expect "8 encrypted objects uploaded (1 pg + 4 mongo + counts + sums + manifest)" 8 "$n_objects"
grep -q 'only absolute checks applied' "$TMP/backup.err" && pass "first run: no previous backup, absolute checks only" || fail "first-run guard message"

echo "== 4. encryption and access"
DL="$TMP/download"; mkdir -p "$DL"
AWS_RUN_MOUNTS="$DL:/work" as_owner aws_run s3 cp --recursive --only-show-errors --no-progress "s3://$BUCKET/$PREFIX/" /work/ >/dev/null
plain_like=0; not_pgp=0
for f in $(find "$DL" -name '*.gpg'); do
    head -c 5 "$f" | grep -q 'PGDMP' && plain_like=$((plain_like + 1))
    [ "$(head -c 2 "$f" | od -An -tx1 | tr -d ' \n')" = "1f8b" ] && plain_like=$((plain_like + 1))
    # First OpenPGP packet must be tag 1 = public-key encrypted session key.
    # (gpg exits non-zero here because the box cannot decrypt; capture, then grep.)
    packets="$(gpg --homedir "$BOX_GPG" --list-packets "$f" 2>/dev/null || true)"
    printf '%s\n' "$packets" | grep -Eq '^# off=0 ctb=[0-9a-f]+ tag=1 ' || not_pgp=$((not_pgp + 1))
done
expect "no object starts with a pg_dump or gzip header" 0 "$plain_like"
expect "every object is a gpg public-key encrypted packet" 0 "$not_pgp"
pgdump_enc="$(find "$DL" -name 'postgres-*.dump.gpg' | head -n 1)"
if docker exec -i potatoai_postgres pg_restore --list <"$pgdump_enc" >/dev/null 2>&1; then fail "pg_restore can read the encrypted dump"; else pass "pg_restore cannot read the encrypted dump"; fi
if gpg --homedir "$BOX_GPG" --batch --decrypt "$pgdump_enc" >/dev/null 2>&1; then fail "box keyring decrypted a backup"; else pass "box keyring (public key only) cannot decrypt"; fi
# Decrypt to a file, not `| head -c 5`: with pipefail, head closing the pipe early
# SIGPIPEs gpg and the check failed at random.
if gpg --homedir "$OWNER_GPG" --batch --quiet --decrypt "$pgdump_enc" >"$TMP/owner-decrypt.dump" 2>/dev/null \
   && [ "$(head -c 5 "$TMP/owner-decrypt.dump")" = "PGDMP" ]; then rm -f "$TMP/owner-decrypt.dump"; pass "owner private key decrypts to a pg_dump archive"; else fail "owner decrypt"; fi
man_enc="$(find "$DL" -name 'manifest.json.gpg' | head -n 1)"
gpg --homedir "$OWNER_GPG" --batch --quiet --decrypt "$man_enc" >"$TMP/manifest.json" 2>/dev/null
if "$PY" -I -c '
import json, sys
m = json.load(open(sys.argv[1]))
assert m["backup_id"] == sys.argv[2]
users = m["postgres"]["potatoai_localtest"]["objects"]["users"]
assert users["rows"] > 0 and "rows_after" in users
assert len(m["artifacts"]) == 6
assert m["mongo"]["potatoai_localtest_communication"]["objects"]["backup_drill"]["rows"] == 200
print("manifest ok:", m["postgres"]["potatoai_localtest"]["total_rows"], "pg rows,",
      sum(d["total_rows"] for d in m["mongo"].values()), "mongo docs")' "$(hostpath "$TMP/manifest.json")" "$BACKUP_ID"; then
    pass "manifest.json is valid JSON with per-table / per-collection counts (rows + rows_after)"
else
    fail "manifest.json invalid"
fi
if as_writer aws_run s3 ls "s3://$BUCKET/$PREFIX/" >/dev/null 2>&1; then fail "writer can LIST the backup bucket"; else pass "writer credential cannot list"; fi
key="$(find "$DL" -name 'manifest.json.gpg' | head -n 1)"; key="${key#"$DL"/}"
if as_writer aws_run s3 cp "s3://$BUCKET/$PREFIX/$key" - >/dev/null 2>&1; then fail "writer can READ a backup"; else pass "writer credential cannot read"; fi
code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:9000/$BUCKET/$PREFIX/$key")"
expect "anonymous GET of a backup object is denied" 403 "$code"

echo "== 5. restore.sh into fresh DBs (owner key)"
run_restore --target localtest --backup "$BACKUP_ID" --cleanup; rc=$?
expect "restore.sh --backup exit code" 0 "$rc"
grep -q 'every table/collection count matches the manifest' "$TMP/restore.out" && pass "restored counts == manifest ($(grep -o 'compared [0-9]* objects' "$TMP/restore.out"))" || { fail "restore count comparison"; tail -20 "$TMP/restore.out"; }
grep -q 'dropped restored databases' "$TMP/restore.out" && pass "restored copies dropped (--cleanup)" || fail "cleanup of restored DBs"
run_restore --target localtest --from-dir "$DL/$(dirname "$key")" --cleanup; rc=$?
expect "restore.sh --from-dir (offline copy) exit code" 0 "$rc"
run_restore --target localtest --latest; rc=$?
expect "restore.sh --latest finds $BACKUP_ID (copies kept for inspection)" 0 "$rc"
grep -q "decrypted and verified backup $BACKUP_ID" "$TMP/restore.out" && pass "  --latest picked the newest complete set" || fail "  --latest picked the wrong set"
lc_id="$(printf '%s' "$BACKUP_ID" | tr 'A-Z' 'a-z')"
users_restored="$(echo 'SELECT count(*) FROM users;' | psql_lt "restore_$lc_id")"
[ "${users_restored:-0}" -ge 6 ] && pass "  restore_$lc_id.users is queryable ($users_restored rows)" || fail "  restored users table"
run_restore --target localtest --backup "$BACKUP_ID"; rc=$?
expect "restoring over an existing restore_* DB is refused" 2 "$rc"
printf 'DROP DATABASE IF EXISTS "restore_%s" WITH (FORCE);\n' "$lc_id" | psql_lt postgres >/dev/null
docker exec -e BK_PFX="restore_${lc_id}_" potatoai_mongodb mongosh --quiet --eval \
    'db.getMongo().getDBNames().filter(n => n.startsWith(process.env.BK_PFX)).forEach(n => db.getSiblingDB(n).dropDatabase())' >/dev/null
left="$(echo "SELECT count(*) FROM pg_database WHERE datname LIKE 'restore\_%';" | psql_lt postgres)"
expect "no restore_* Postgres DBs left behind" 0 "$left"

echo "== 6. restore refusals"
run_restore --backup "$BACKUP_ID"; rc=$?
expect "restore without --target is refused" 2 "$rc"
RESTORE_LOCALTEST_NETWORK=not-the-localtest-network run_restore --target localtest --backup "$BACKUP_ID"; rc=$?
expect "restore into containers not on the localtest network is refused" 2 "$rc"
grep -q 'does not look like the localtest stack' "$TMP/restore.out" && pass "refusal explains why" || fail "refusal message"
left="$(echo "SELECT count(*) FROM pg_database WHERE datname LIKE 'restore\_%';" | psql_lt postgres)"
expect "refused restores created nothing" 0 "$left"

echo "== 7. guard"
sleep 1   # backup ids have 1-second resolution
run_backup; rc=$?
expect "second normal backup passes the comparison" 0 "$rc"
SECOND_ID="$(sed -n 's/^BACKUP_ID=//p' "$TMP/backup.out" | tr -d '\r')"
DRILL_IDS="$DRILL_IDS $SECOND_ID"
grep -q "compared with last good backup: $BACKUP_ID" "$TMP/backup.err" && pass "second run compared against $BACKUP_ID" || fail "second run comparison message"
before_objects="$(count_objects)"; before_state="$(cat "$TMP/state/last-good-id")"
expect "16 objects after two good backups" 16 "$before_objects"

# Empty data dir simulation: the drill's OWN brand-new containers with the SAME DB
# names, no network, no published ports. potatoai_postgres / potatoai_mongodb are
# only read from in this drill.
docker run -d --name "$EMPTY_PG" --label "$DRILL_LABEL" --network none \
    -e POSTGRES_USER="$PG_USER_LT" -e POSTGRES_PASSWORD=drill -e POSTGRES_DB=potatoai_localtest postgres:16-alpine >/dev/null
docker run -d --name "$EMPTY_MONGO" --label "$DRILL_LABEL" --network none mongo:7 >/dev/null
for i in $(seq 1 60); do docker exec "$EMPTY_PG" pg_isready -U "$PG_USER_LT" -d potatoai_localtest >/dev/null 2>&1 && break; sleep 1; done
for i in $(seq 1 60); do docker exec "$EMPTY_MONGO" mongosh --quiet --eval 'db.runCommand({ping:1}).ok' >/dev/null 2>&1 && break; sleep 1; done
sleep 2
for c in "$EMPTY_PG" "$EMPTY_MONGO"; do
    [ "$(docker inspect -f '{{index .Config.Labels "potatoai.drill"}} {{.HostConfig.NetworkMode}}' "$c" | tr -d '\r')" = "backup none" ] \
        && pass "throwaway $c is a labelled drill container with no network" || fail "throwaway $c setup"
done
: >"$TMP/hook.log"

sleep 1; run_backup PG_CONTAINER="$EMPTY_PG" MONGO_CONTAINER="$EMPTY_MONGO"; rc=$?
expect "EMPTY Postgres + EMPTY Mongo is refused (exit 4)" 4 "$rc"
grep -q 'GUARD: table potatoai_localtest.users does not exist' "$TMP/backup.err" && pass "  reason: users table missing" || fail "  users-missing reason"
grep -q 'GUARD: mongo database potatoai_localtest_communication total rows 0' "$TMP/backup.err" && pass "  reason: Mongo totals collapsed vs last good" || fail "  mongo ratio reason"
cp "$TMP/hook.log" "$TMP/hook.refusal.log"

sleep 1; run_backup MONGO_CONTAINER="$EMPTY_MONGO"; rc=$?
expect "real Postgres + EMPTY Mongo is refused (exit 4)" 4 "$rc"
grep -q 'GUARD: Mongo database potatoai_localtest does not exist' "$TMP/backup.err" && pass "  reason: main Mongo DB missing (absolute check)" || fail "  mongo absolute reason"

sleep 1; run_backup PG_CONTAINER="$EMPTY_PG" BACKUP_FORCE=1; rc=$?
expect "BACKUP_FORCE=1 does not bypass the empty-users check (exit 4)" 4 "$rc"

echo 'CREATE TABLE users (id bigint); ' | docker exec -i "$EMPTY_PG" psql -X -q -U "$PG_USER_LT" -d potatoai_localtest
sleep 1; run_backup PG_CONTAINER="$EMPTY_PG"; rc=$?
expect "users table present but EMPTY is refused (exit 4)" 4 "$rc"
grep -q 'GUARD: table potatoai_localtest.users has 0 rows' "$TMP/backup.err" && pass "  reason: users has 0 rows" || fail "  users-empty reason"

expect "refused runs uploaded nothing" "$before_objects" "$(count_objects)"
expect "refused runs left last-good state at the second good backup" "$SECOND_ID" "$(cat "$TMP/state/last-good-id")"
[ "$before_state" = "$SECOND_ID" ] || fail "state bookkeeping"
grep -q 'GUARD REFUSED' "$TMP/backup.log" && pass "refusals are in the backup log file" || fail "log file"

echo "== 8. config refusals"
grep -v '^BACKUP_AWS_' "$TMP/backup.env" >"$TMP/nocreds.env"   # alert URLs kept, credential removed
sleep 1; run_backup BACKUP_ENV_FILE="$TMP/nocreds.env"; rc=$?
expect "no upload credential is refused (exit 2), host AWS_* never used" 2 "$rc"
grep -q 'no upload credential' "$TMP/backup.err" && pass "  reason: no upload credential" || fail "  no-credential reason"
printf 'AWS_BUCKET="%s"\n' "$BUCKET" >"$TMP/app-same.env"
sleep 1; run_backup BACKUP_APP_ENV_FILE="$TMP/app-same.env"; rc=$?
expect "BACKUP_BUCKET equal to the app's AWS_BUCKET is refused (exit 2)" 2 "$rc"
mkdir -p "$TMP/state/.lock"
sleep 1; run_backup; rc=$?
expect "a held lock is refused (exit 7)" 7 "$rc"
rmdir "$TMP/state/.lock"
expect "config refusals uploaded nothing" "$before_objects" "$(count_objects)"

echo "== 9. alerting and secret hygiene"
sleep 1
grep -q "^GET	/hc/$HOOK_TOKEN/start	" "$TMP/hook.log" && pass "healthcheck /start pinged at the beginning of a run" || fail "no /start ping"
grep -E "^POST	/hc/$HOOK_TOKEN/fail	.*GUARD REFUSED" "$TMP/hook.refusal.log" >/dev/null && pass "guard refusal pinged healthcheck /fail with the reason" || fail "no /fail ping on refusal"
grep -E "^POST	/hook/$HOOK_TOKEN	.*exit 4.*GUARD" "$TMP/hook.refusal.log" >/dev/null && pass "guard refusal POSTed the failure webhook" || fail "no webhook on refusal"
grep -E "^POST	/hook/$HOOK_TOKEN	.*exit 2.*no upload credential" "$TMP/hook.log" >/dev/null && pass "config error POSTed the failure webhook" || fail "no webhook on config error"
grep -E "^POST	/hook/$HOOK_TOKEN	.*exit 7" "$TMP/hook.log" >/dev/null && pass "held lock POSTed the failure webhook" || fail "no webhook on lock"
: >"$TMP/hook.log"
sleep 1; run_backup; rc=$?
expect "third normal backup" 0 "$rc"
DRILL_IDS="$DRILL_IDS $(sed -n 's/^BACKUP_ID=//p' "$TMP/backup.out" | tr -d '\r')"
grep -E "^POST	/hc/$HOOK_TOKEN	.*ok" "$TMP/hook.log" >/dev/null && pass "success pinged the healthcheck URL (dead-man's switch)" || fail "no success ping"
grep -q "/hook/" "$TMP/hook.log" && fail "webhook fired on a successful run" || pass "no failure webhook on success"
cat "$TMP/backup.log" >>"$ALL_OUT"
leaks=0
for s in backupwriter-secret localtest-secret "$HOOK_TOKEN"; do
    grep -qF -- "$s" "$ALL_OUT" && { leaks=$((leaks + 1)); echo "  leaked: a value of length ${#s}"; }
done
expect "no secret (writer secret, owner secret, webhook token) in any backup/restore output or log" 0 "$leaks"
