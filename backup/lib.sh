# shellcheck shell=bash
# Shared helpers for backup.sh / restore.sh. Sourced, not executed.
# Runs on the Ubuntu host (bash) and in Git Bash on Windows for local drills.
# Needs only: bash, docker, gpg, awk, sed, sha256sum. No jq, no python, no host aws.

# Git Bash would rewrite "/backup" style args passed to docker into C:\... paths.
export MSYS_NO_PATHCONV=1
export MSYS2_ARG_CONV_EXCL='*'

BACKUP_AWS_IMAGE="${BACKUP_AWS_IMAGE:-amazon/aws-cli:2.22.35}"

is_windows() { case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) return 0 ;; *) return 1 ;; esac; }

# Path as the Docker daemon sees it (for -v mounts).
hostpath() {
    if is_windows && command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi
}

LOG_FILE="${LOG_FILE:-/dev/null}"
log() {
    local line
    line="$(date -u +%Y-%m-%dT%H:%M:%SZ) [$$] $*"
    printf '%s\n' "$line" >&2
    printf '%s\n' "$line" >>"$LOG_FILE" 2>/dev/null || true
}
die() { local code="$1"; shift; log "ERROR: $*"; exit "$code"; }

require_cmd() { command -v "$1" >/dev/null 2>&1 || die 2 "required command '$1' not found"; }

# ── secrets hygiene ─────────────────────────────────────────────────────────
# Never let `bash -x` echo credential values: callers run this first thing.
no_xtrace() { { set +x; } 2>/dev/null; }

# load_env_file <file> <name-regex>
# Reads KEY=VALUE lines whose KEY matches the regex and exports them, WITHOUT
# sourcing the file (no code execution) and without overriding a variable that is
# already set in the environment. Values are never printed; only the count is logged.
load_env_file() {
    local file="$1" re="$2" line key val n=0
    [ -f "$file" ] || return 0
    if ! is_windows; then
        case "$(stat -c '%a' "$file" 2>/dev/null)" in
            600|400) ;;
            *) log "WARNING: $file is readable by group/others; run: chmod 600 $file" ;;
        esac
    fi
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        case "$line" in ''|'#'*) continue ;; esac
        line="${line#export }"
        key="${line%%=*}"
        [ "$key" != "$line" ] || continue
        printf '%s' "$key" | grep -Eq "^($re)$" || continue
        [ -z "${!key+x}" ] || continue          # environment wins
        val="${line#*=}"
        case "$val" in
            \"*\") val="${val#\"}"; val="${val%\"}" ;;
            \'*\') val="${val#\'}"; val="${val%\'}" ;;
        esac
        export "$key=$val"
        n=$((n + 1))
    done <"$file"
    log "loaded $n setting(s) from $file"
}

# env_file_value <file> <KEY>: one value from a dotenv file, for comparisons only.
env_file_value() {
    [ -f "$1" ] || return 0
    sed -n "s/^[[:space:]]*\(export \)\{0,1\}$2=//p" "$1" | tail -n 1 | tr -d '\r' | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

# ── alerting ─────────────────────────────────────────────────────────────────
# BACKUP_HEALTHCHECK_URL  healthchecks.io-style ping URL: <url>/start, <url> (ok),
#                         <url>/fail. A dead-man's switch: it also alerts when cron
#                         never ran at all, which no failure hook can.
# BACKUP_ALERT_WEBHOOK_URL  optional: POSTed {"text": ..., "content": ...} on failure
#                         (Slack and Discord incoming webhooks both accept it).
# Both URLs embed a secret token. They go to curl through a config on stdin (never on
# argv, so not in `ps`), and curl's own error output is discarded.
_curl_secret_url() {  # <url> [json-body]
    local url="$1" body="${2:-}"
    command -v curl >/dev/null 2>&1 || { log "ALERT NOT DELIVERED: curl is not installed"; return 1; }
    url="${url//\\/\\\\}"; url="${url//\"/\\\"}"
    if [ -n "$body" ]; then
        printf 'url = "%s"\n' "$url" | curl -sS -o /dev/null --max-time 15 --retry 2 -K - \
            -H 'Content-Type: application/json' --data-binary "$body" 2>/dev/null
    else
        printf 'url = "%s"\n' "$url" | curl -sS -o /dev/null --max-time 15 --retry 2 -K - 2>/dev/null
    fi
}
json_str() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr '\n\t' '  '; }

hc_ping() {  # start | ok | fail  [message]
    [ -n "${BACKUP_HEALTHCHECK_URL:-}" ] || return 0
    local suffix=""
    case "$1" in start) suffix="/start" ;; fail) suffix="/fail" ;; esac
    if [ -n "${2:-}" ]; then
        _curl_secret_url "${BACKUP_HEALTHCHECK_URL%/}$suffix" "{\"text\": \"$(json_str "$2")\"}" \
            || log "healthcheck ping ($1) not delivered"
    else
        _curl_secret_url "${BACKUP_HEALTHCHECK_URL%/}$suffix" || log "healthcheck ping ($1) not delivered"
    fi
}

alert() {  # <message>
    local msg="[potatoaihub backup @ $(hostname)] $*" sent=0
    if [ -n "${BACKUP_ALERT_WEBHOOK_URL:-}" ]; then
        local j; j="$(json_str "$msg")"
        if _curl_secret_url "$BACKUP_ALERT_WEBHOOK_URL" "{\"text\": \"$j\", \"content\": \"$j\"}"; then
            sent=1
        else
            log "ALERT NOT DELIVERED to BACKUP_ALERT_WEBHOOK_URL"
        fi
    fi
    if [ -n "${BACKUP_HEALTHCHECK_URL:-}" ]; then hc_ping fail "$msg" && sent=1; fi
    [ "$sent" = 1 ] && log "alert sent" \
        || log "no alert channel configured (BACKUP_HEALTHCHECK_URL / BACKUP_ALERT_WEBHOOK_URL); failure is only in this log"
}

# mongo_list_dbs <container>: every non-system database, space separated.
mongo_list_dbs() {
    # shellcheck disable=SC2086
    docker exec "$1" mongosh --quiet ${MONGO_SHELL_ARGS:-} --eval \
        'print(db.getMongo().getDBNames().filter(n => !["admin","config","local"].includes(n)).sort().join(" "))'
}

container_running() {
    [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = "true" ]
}

# ── row / document counts ────────────────────────────────────────────────────
# Output format (TSV, one object per line, sorted):
#   kind  db_label  object  rows  bytes
# backup.sh counts before AND after the dumps and appends a 6th column, rows_after,
# so counts.tsv brackets what the dump captured even while the app is writing.
# db_label is the SOURCE database name, so counts taken on a restored copy
# (different physical name) line up with the manifest.

# pg_counts <container> <user> <physical_db> <label>
pg_counts() {
    local c="$1" u="$2" db="$3" label="$4"
    docker exec -i "$c" psql -X -v ON_ERROR_STOP=1 -U "$u" -d "$db" -tA -F "$(printf '\t')" <<'SQL' |
SELECT c.relname,
       (xpath('/row/c/text()',
              query_to_xml(format('select count(*) as c from %I.%I', n.nspname, c.relname), false, true, '')))[1]::text,
       pg_total_relation_size(c.oid)
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r' AND n.nspname = 'public'
ORDER BY c.relname;
SQL
    awk -F '\t' -v OFS='\t' -v label="$label" 'NF==3 {print "pg", label, $1, $2, $3}'
    return "${PIPESTATUS[0]}"
}

# mongo_counts <container> "<label>:<physical> <label>:<physical> ..." [extra mongosh args]
mongo_counts() {
    local c="$1" pairs="$2"
    # shellcheck disable=SC2016
    local js='
const pairs = (process.env.BK_PAIRS || "").split(/\s+/).filter(Boolean);
const existing = db.getMongo().getDBNames();
for (const p of pairs) {
  const [label, name] = p.split(":");
  if (!existing.includes(name)) continue;
  const d = db.getSiblingDB(name);
  const infos = d.getCollectionInfos({ type: "collection" }).map(i => i.name).sort();
  for (const coll of infos) {
    if (coll.startsWith("system.")) continue;
    let size = 0;
    try { const s = d.runCommand({ collStats: coll }); size = Number(s.size || 0); } catch (e) {}
    print(["mongo", label, coll, String(d.getCollection(coll).countDocuments({})), String(size)].join("\t"));
  }
}'
    # shellcheck disable=SC2086
    docker exec -e BK_PAIRS="$pairs" "$c" mongosh --quiet ${MONGO_SHELL_ARGS:-} --eval "$js"
}

# ── S3 via the amazon/aws-cli image (no host install) ───────────────────────
# Credentials: AWS_PROFILE (+ ~/.aws mounted read-only) or AWS_ACCESS_KEY_ID /
# AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN passed by NAME (values never on argv).
# S3_ENDPOINT optional (e.g. http://127.0.0.1:9000 for local SeaweedFS).
# Extra -v mounts: AWS_RUN_MOUNTS="hostdir:/ctrdir[:ro] ..."
aws_run() {
    local region="${AWS_REGION:-${AWS_DEFAULT_REGION:-ap-southeast-2}}"
    local endpoint="${S3_ENDPOINT:-}"
    local args=(run --rm -i -e AWS_REGION="$region" -e AWS_DEFAULT_REGION="$region" -e AWS_PAGER=)
    local loopback=0
    case "$endpoint" in *//127.0.0.1*|*//localhost*) loopback=1 ;; esac

    if [ -n "${AWS_DOCKER_NETWORK:-}" ]; then
        args+=(--network "$AWS_DOCKER_NETWORK")
    elif [ "$loopback" = 1 ]; then
        if is_windows; then
            # Docker Desktop: the host's loopback is host.docker.internal.
            endpoint="$(printf '%s' "$endpoint" | sed -E 's#//(127\.0\.0\.1|localhost)#//host.docker.internal#')"
        else
            args+=(--network host)
        fi
    fi

    if [ -n "${AWS_PROFILE:-}" ]; then
        local awsdir="${AWS_CONFIG_DIR:-$HOME/.aws}"
        [ -d "$awsdir" ] || die 2 "AWS_PROFILE is set but $awsdir does not exist"
        args+=(-v "$(hostpath "$awsdir"):/root/.aws:ro" -e AWS_PROFILE)
    else
        args+=(-e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN)
    fi

    local m
    for m in ${AWS_RUN_MOUNTS:-}; do
        local hp="${m%%:*}" rest="${m#*:}"
        args+=(-v "$(hostpath "$hp"):$rest")
    done

    args+=("$BACKUP_AWS_IMAGE")
    if [ -n "$endpoint" ]; then args+=(--endpoint-url "$endpoint"); fi
    docker "${args[@]}" "$@"
}

# sha256 of a file (hex only)
sha256_of() { sha256sum "$1" | awk '{print $1}'; }

# bytes of a file
bytes_of() { wc -c <"$1" | tr -d ' '; }
