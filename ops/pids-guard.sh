#!/usr/bin/env bash
# pids-guard: alert before a potatoai_* container runs out of cgroup pids.
#
# Why: on 2026-11-15 and again 2026-11-29 potatoai_mongodb filled its pids limit (4507/4520) with
# zombie healthcheck mongosh processes that mongod (PID 1) never reaped. Nothing alerted; the
# healthcheck went "unhealthy" and `compose up` of anything depending on mongodb stopped working.
# `init: true` fixes the cause; this guard catches any container that starts leaking again.
#
# Cron (hourly):  7 * * * * /home/ubuntu/potatoaihub/docker/ops/pids-guard.sh >>/home/ubuntu/potatoaihub/backup-state/pids-guard.log 2>&1
#
# Alerting: MONGO_GUARD_HEALTHCHECK_URL in ~/potatoaihub/backup.env, a healthchecks.io check of its
# own (period 1h, grace 2h). Every run pings it: OK -> <url>, over threshold -> <url>/fail. If the box
# or cron dies, the missing pings alert too. Never reuse BACKUP_HEALTHCHECK_URL: an OK ping here would
# mask a failed backup. Read-only: it never restarts anything.
set -u

WARN_PCT="${PIDS_GUARD_WARN_PCT:-50}"
ENV_FILE="${PIDS_GUARD_ENV_FILE:-$HOME/potatoaihub/backup.env}"
URL=""
if [ -r "$ENV_FILE" ]; then
    URL="$(grep -E '^MONGO_GUARD_HEALTHCHECK_URL=' "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '"'"'"' ')"
fi

ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# URL embeds a secret token: pass it to curl via a config on stdin, never on argv.
ping() {  # <suffix> <body>
    [ -n "$URL" ] || return 0
    printf 'url = "%s"\n' "${URL%/}$1" | curl -sS -o /dev/null --max-time 15 --retry 2 \
        --data-binary "$2" -K - 2>/dev/null || echo "$(ts) healthcheck ping not delivered"
}

report=""
bad=0
for name in $(docker ps --format '{{.Names}}' | grep '^potatoai_'); do
    id="$(docker inspect -f '{{.Id}}' "$name" 2>/dev/null)" || continue
    cg="/sys/fs/cgroup/system.slice/docker-$id.scope"
    [ -r "$cg/pids.current" ] || continue
    cur="$(cat "$cg/pids.current")"
    max="$(cat "$cg/pids.max")"
    thr="$(wc -l < "$cg/cgroup.threads")"
    line="$name pids=$cur/$max live_threads=$thr"
    if [ "$max" != "max" ] && [ $((cur * 100 / max)) -ge "$WARN_PCT" ]; then
        bad=1
        report="$report OVER ${WARN_PCT}%: $line;"
    elif [ "$name" = potatoai_mongodb ]; then
        report="$report $line;"
    fi
done

if [ "$bad" = 1 ]; then
    echo "$(ts) ALERT$report"
    ping /fail "pids-guard:$report Fix for mongodb: up -d --no-deps --force-recreate mongodb (header of docker/ops/pids-guard.sh)."
    exit 1
fi
echo "$(ts) ok$report"
ping "" "ok$report"
[ -n "$URL" ] || echo "$(ts) no MONGO_GUARD_HEALTHCHECK_URL in $ENV_FILE; result is only in this log"
