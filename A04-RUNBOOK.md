# A04 runbook: PHP-FPM capacity, admin pool, Mongo cache, swap (owner steps)

Replica Phase 1, item A04 (infra part), approved 2026-11-23. Everything below changes
**production** and is for the owner to run by hand on the box (`ssh potatoaihub`). Nothing
here has been applied to production. Pick a quiet time: steps 4 and 5 each cut any chat reply
that is streaming at that moment.

## What changes and why

SSE chat streams (up to 300s) each hold one PHP-FPM worker. Production ran the php image's
stock pool, `pm.max_children = 5`, so 5 open streams queued **every** other request behind
them, including the owner's Filament panel. Measured locally before the change: with 5 slow
streams open, `/up`, `/api/auth/config` and `/admin/login` all timed out (10s+).

| Change | File | Effect |
|---|---|---|
| Chat pool `www`: dynamic, `max_children 12`, `max_requests 500`, `request_terminate_timeout 330s` | `php/fpm-pools.conf` | 12 streams before queueing; a stuck stream is killed after 330s |
| Admin pool `admin` on :9001: ondemand, 3 workers | `php/fpm-pools.conf` | streams can never fill it |
| Mount the pools file into `app` | `docker-compose.prod.yml` (`app` volumes) | no rebuild needed |
| Route `/admin`, `/livewire`, `/filament` to `app:9001` | `nginx/backend.prod.conf` (map at the top) | the panel uses the reserved pool |
| `mongod --wiredTigerCacheSizeGB 0.75` | `docker-compose.prod.yml` (`mongodb` command) | Mongo cache about 1.5 GB → 768 MiB |
| 2 GB swapfile, `vm.swappiness=10` | host only | a rare spike swaps instead of the OOM killer |
| `COPY` of the pools file | `php/Dockerfile.production` | image stays self-contained. Takes effect on the next rebuild; **no rebuild is needed now** |

`/up` and `/api` stay on the chat pool on purpose: if the chat pool is full, `/up` going slow
is the truth (a user's request would queue too). The backend's per-user cap
(`CHAT_MAX_OPEN_STREAMS`, default 2, 429 `STREAM_LIMIT`) ships separately with the backend
`git pull`. It stops one user taking more than 2 of the 12 workers. Its slot TTL
(`CHAT_STREAM_SLOT_TTL`, default 600s) is longer than the 330s worker cap, so a killed worker's slot
always expires.

## Measurements (localtest, PHP 8.4, this codebase, 2026-11-23)

Sampled from `/proc` inside `potatoai_app` by `localtest/tests/a04_capacity.py` (plus one manual run
with image uploads). "anon" is the worker's private memory. The opcache segment is shared and counted once.

| What | Per worker |
|---|---|
| Idle worker | anon 11.4 MiB (RSS 63-76 MiB, of which 37-52 is shared opcache) |
| Streaming a text reply (`[fake:slow]`, 3/5/10/12 at once) | anon 11.0-12.8 MiB. 12 streams = 135 MiB total anon |
| Streaming with an 8.3 MB PNG attached | 66.3 MiB anon peak during the upload, 36 MiB steady (RSS high-water 136.5) |
| Admin pool worker after `/admin/login` | anon 13.4 MiB (RSS 65.5) |
| FPM master | anon 7.9 MiB |
| opcache in use | 64.4 MiB code + 11.1 MiB interned strings (2,010 scripts), of 256 + 16 MiB configured |

For comparison, the other local containers (small data sets) used: mongod 299 MiB, queue 70, Reverb 89,
Postgres 40, Redis 9, each nginx 17.

Probe latency on this Windows/Docker Desktop box is 0.5-1.7s even when idle (bind-mount I/O), so the test
compares against its own idle baseline.

| Scenario | Before (1 pool, 5 workers) | After (12 + 3 admin) |
|---|---|---|
| 3 streams open | all probes 200, worst 1.8s | — |
| 10 streams open | (impossible: only 5 workers) | `/up` 0.71s, `/api/auth/config` 0.76s, `/admin/login` 2.13s, all 200 |
| Chat pool full (5 / 12 streams) | `/up`, `/api`, `/admin/login` **all time out** | `/admin/login` **200 in 0.81s**. `/up` and `/api` time out (expected, same pool) |

## How 12 was chosen (4 GB box)

The plan guessed 12-15. Budget in MiB. MemTotal on a 4 GB instance is about 3,800 after kernel
reservations; check it with `free -m` in step 0.

| Consumer | MiB | Basis |
|---|---|---|
| OS, dockerd, containerd, tailscaled, sshd, agents | 400 | estimate |
| Mongo WiredTiger cache | 768 | the new flag |
| Mongo outside the cache: connections, journal, `mongosh` health check every 10s | 250 | 299 measured locally with a near-empty cache |
| Postgres: 128 shared_buffers + about 20 backends × 10 | 350 | default config |
| Redis | 50 | 9 measured |
| backend-nginx + frontend nginx + Caddy | 100 | 17 each measured, Caddy estimated |
| queue worker (image jobs hold images) | 200 | 70 measured idle |
| scheduler + its `schedule:run` each minute | 80 | |
| Reverb | 100 | 89 measured |
| FPM master | 10 | 7.9 measured |
| opcache, worst case (filled by wasted copies after many `git pull` deploys) | 272 | 256 + 16 configured. 75 in use today |
| Admin pool, 3 × 70 | 210 | 66 measured peak |
| Page-cache floor for Postgres/Mongo files (soft, reclaimable) | 300 | |
| **Total fixed** | **3,090** | |
| **Left for the chat pool** | **about 710** (1,010 if the page-cache floor is given up) | |

| Per chat worker | Workers that fit 710 | fit 1,010 |
|---|---|---|
| 66 MiB (every worker mid-upload at the same instant) | 10 | 15 |
| 36 MiB (every worker streaming with an attachment) | 19 | 28 |
| 13 MiB (text streams) | 54 | 77 |

**12** sits between the strict worst case (10) and the worst case with the soft page cache given up (15).
Every worker uploading 8 MB at the same instant is very unlikely: uploads last seconds, streams minutes,
and one user can hold at most 2 slots. The 2 GB swap covers the rare overlap, and covers one
pathological request too (`memory_limit` is still 512M). That gives 12 concurrent replies, for
example 6 users at the 2-stream cap, against today's 5.

## Steps

All compose commands run from `~/potatoaihub/docker` with:

```bash
cd ~/potatoaihub/docker
COMPOSE="docker compose --env-file .env.production -f docker-compose.prod.yml"
```

Never use `compose restart` (it re-IPs containers and nginx 502s). Always use `up -d --no-deps`.
This runbook does not touch `frontend`, `edge`, `frontend-dist` or the backend checkout.

### 0. Look before changing anything (read-only)

```bash
free -m                          # note MemTotal / used / available
swapon --show                    # expect nothing (no swap yet)
df -h /                          # need at least 3 GB free for the swapfile
docker stats --no-stream         # baseline memory per container; keep the output
cd ~/potatoaihub/docker && git status --short && git log --oneline -1
git diff                         # the server's own uncommitted edits (the edge edits). Keep this output.
sudo ls ~/potatoaihub/data/mongodb/db | head   # must list WiredTiger* and collection-*.wt files, not be empty
```

If `data/mongodb/db` is empty, **stop**: recreating Mongo against an empty directory starts a new, empty database.

### 1. Swapfile (2 GB, swappiness 10)

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-potatoai-swap.conf
sudo sysctl -p /etc/sysctl.d/99-potatoai-swap.conf
swapon --show && free -m         # expect /swapfile 2G, Swap total about 2047
```

Swappiness 10 keeps the kernel using RAM until it is actually short, so swap is a safety net rather than
a slowdown.

### 2. Get the docker/ changes onto the box **without overwriting the server's edits**

Precondition: the A04 changes are committed and pushed to the docker repo's `master` (they are uncommitted
on the workstation today). The server's `docker-compose.prod.yml` has uncommitted `edge` edits that are
not in git. **Merge, never overwrite**: no `git checkout -- …`, no `git reset --hard`, no copying the
workstation file over the server's.

```bash
cd ~/potatoaihub/docker
mkdir -p ~/a04-backup
cp docker-compose.prod.yml nginx/backend.prod.conf ~/a04-backup/     # exact pre-A04 server copies, for rollback
git stash push -m "server-local compose edits before A04" -- docker-compose.prod.yml   # only the compose file; the live Caddyfile edit stays on disk (A04 does not touch it)
git pull --ff-only origin master
git stash pop                                       # 3-way merge of the server edits back on top
git status --short                                  # docker-compose.prod.yml shows M again (your edge edits)
git diff docker-compose.prod.yml                    # must show your edge edits; the A04 hunks are now committed
```

The A04 hunks touch only the `app` volumes and the `mongodb` command. The server edits are in `edge`, so
the pop should merge cleanly. If it reports a conflict, open the file, keep **both** sides (your edge
lines and the A04 lines from the appendix), remove the markers, then `git add docker-compose.prod.yml &&
git stash drop`. If the pull itself fails, stop and run `git stash pop` to put the edits back as they were.

Alternative without git: leave the repo alone and hand-apply the three hunks in the appendix to the
server's files, plus copy `php/fpm-pools.conf` in.

### 3. Pre-flight checks (nothing running is touched)

```bash
$COMPOSE config --quiet && echo COMPOSE_OK
$COMPOSE config | grep -n -E 'zz-pools|wiredTigerCacheSizeGB' # expect the app mount line and the mongod flag
$COMPOSE config | grep -n -A12 '^  edge:'                     # your edge edits are still there
# FPM config test: current image + new mount, one-off container, not the live app
$COMPOSE run --rm --no-deps --entrypoint php-fpm app -tt 2>&1 \
  | grep -E '\[(www|admin)\]|listen =|pm =|pm.max_children|request_terminate_timeout|test is successful'
#   expect: [www] listen = 9000, pm = dynamic, pm.max_children = 12, request_terminate_timeout = 330s
#           [admin] listen = 9001, pm = ondemand, pm.max_children = 3, ... test is successful
# nginx syntax test of the new conf in a throwaway container
docker run --rm -v "$PWD/nginx/backend.prod.conf:/etc/nginx/conf.d/default.conf:ro" nginx:alpine nginx -t
```

Do not continue unless all four pass.

### 4. MongoDB with the smaller cache

```bash
$COMPOSE up -d --no-deps mongodb        # command changed → recreated on the same bind-mounted data
docker ps --filter name=potatoai_mongodb --format '{{.Status}}'   # wait for (healthy), up to ~30s
docker exec potatoai_mongodb mongosh --quiet --eval \
  'db.serverStatus().wiredTiger.cache["maximum bytes configured"]'   # expect 805306368 (768 MiB)
docker exec potatoai_mongodb mongosh --quiet potatoai_db --eval 'db.chats.estimatedDocumentCount()'   # non-zero, as before
$COMPOSE exec -T app php artisan queue:restart                    # the long-lived worker reconnects cleanly
```

Chat is unavailable for the ~10-20s Mongo takes to come back.

### 5. App with the two pools, then backend-nginx with the routing

Order matters. The **app** goes first: the old nginx conf only knows :9000, which still exists.
Then **backend-nginx**, which must be *recreated*, not reloaded. `git pull` replaced
`backend.prod.conf` with a new file (new inode), and a single-file bind mount keeps showing the old
one until the container is recreated.

```bash
$COMPOSE up -d --no-deps app                       # new mount → recreated. Open streams are cut.
docker logs --since 1m potatoai_app 2>&1 | tail -5 # expect "fpm is running" and "ready to handle connections", no ERROR
$COMPOSE exec -T app php-fpm -tt 2>&1 | grep -E '\[(www|admin)\]|pm.max_children'
$COMPOSE up -d --no-deps --force-recreate backend-nginx
docker exec potatoai_backend_nginx nginx -T 2>/dev/null | grep -n -E 'map \$request_uri|app:9001'
```

Expect up to ~10s of 502s on `/api` right after the app recreate: nginx caches the old `app` address for
`valid=10s`. `frontend` and Caddy re-resolve `backend-nginx` by name, so neither needs touching (fixed
2026-08-26).

### 6. Verify

```bash
free -m; swapon --show; docker stats --no-stream
# routing: the admin pool is ondemand, so it has 0 workers until a panel request arrives.
# ([a]dmin keeps grep from counting its own command line.)
docker exec potatoai_app sh -c 'grep -al "pool [a]dmin" /proc/[0-9]*/cmdline 2>/dev/null | wc -l'   # 0 (after 60s idle)
curl -s -o /dev/null -w 'up       %{http_code} %{time_total}s\n' https://cpanel.potatoaihub.com/up
curl -s -o /dev/null -w 'api      %{http_code} %{time_total}s\n' https://www.potatoaihub.com/api/auth/config
docker exec potatoai_app sh -c 'grep -al "pool [a]dmin" /proc/[0-9]*/cmdline 2>/dev/null | wc -l'   # still 0: /up and /api use www
curl -s -o /dev/null -w 'panel    %{http_code} %{time_total}s\n' https://cpanel.potatoaihub.com/admin/login
docker exec potatoai_app sh -c 'grep -al "pool [a]dmin" /proc/[0-9]*/cmdline 2>/dev/null | wc -l'   # 1: the panel used :9001
```

Then by hand:

- log in to the panel at `https://cpanel.potatoaihub.com/admin` and open a couple of pages (Livewire POSTs go to :9001 too)
- send a chat message on www and on the Android app: the reply streams as before
- `docker logs --since 15m potatoai_app 2>&1 | grep -iE 'error|warning'` shows nothing new

Keep watching afterwards:

```bash
docker logs --since 24h potatoai_app 2>&1 | grep -E 'reached pm.max_children|terminate|SIGKILL|exited on signal'
```

`server reached pm.max_children setting (12)` means the chat pool was full at some point. That is the
signal to revisit the budget, together with `free -m` (swap use). `execution timed out` /
`request_terminate_timeout` lines mean a request ran past 330s and was killed.

## Rollback

Each part rolls back on its own. For the pools, do nginx **before** the app, otherwise `/admin`
502s while nginx still points at a :9001 that is gone.

```bash
cd ~/potatoaihub/docker
# Pools + routing
cp ~/a04-backup/backend.prod.conf nginx/backend.prod.conf
$COMPOSE up -d --no-deps --force-recreate backend-nginx
cp ~/a04-backup/docker-compose.prod.yml docker-compose.prod.yml   # pre-A04 server copy, edge edits included
$COMPOSE up -d --no-deps app            # back to the image's stock pool (5 workers, one pool)
$COMPOSE up -d --no-deps mongodb        # the same restored file also drops the Mongo flag. Run it to apply.
$COMPOSE exec -T app php artisan queue:restart
# Swap
sudo swapoff /swapfile && sudo sed -i '\|^/swapfile |d' /etc/fstab && sudo rm /swapfile
sudo rm /etc/sysctl.d/99-potatoai-swap.conf && sudo sysctl -w vm.swappiness=60
```

Restoring the backup files leaves the working tree differing from git. Afterwards, `git stash` /
`git checkout` the A04 hunks only once you've decided whether to keep them, and keep the edge edits.

## Follow-ups (not done here)

- **Container memory limits** (`mem_limit`) are deliberately not set. The numbers above come from a small
  local data set. Collect `docker stats --no-stream` on prod for about a week (Mongo and Postgres working
  sets, queue during image jobs) and set limits from the observed peaks plus headroom. Mongo already
  sizes from the explicit flag, so a limit on it would be about 1.1-1.2 GB. Never set a limit below
  `max_children × memory_limit` on `app` without also lowering `memory_limit`.
- Consider `memory_limit = 256M` for web requests (CLI/queue keep 512M): it bounds the worst single
  request at half of today. Needs a check that no chat or upload path needs more.
- The `admin` pool is reserved, not protected: anyone can hit `/admin/login` on cpanel. A `limit_req`
  on the cpanel host (or the optional IP gate, `ADMIN_PANEL_IP_GATE`) would stop someone filling the 3
  admin workers.
- Opcache wasted memory grows with each `git pull` deploy until the opcache restarts itself. If
  `opcache_get_status()` ever shows it near 256 MiB, a planned `up -d --no-deps app` resets it.

## Appendix: the exact hunks (for hand-merging)

`docker-compose.prod.yml`, `app.volumes`, after the `php.production.ini` line:

```yaml
      # A04: chat pool :9000 (12 workers) + reserved admin pool :9001 (3, ondemand).
      # nginx/backend.prod.conf routes /admin, /livewire, /filament to :9001. Only `app`
      # runs FPM, so queue/scheduler/websockets don't need it.
      - ./php/fpm-pools.conf:/usr/local/etc/php-fpm.d/zz-pools.conf:ro
```

`docker-compose.prod.yml`, `mongodb`, after `restart: unless-stopped`:

```yaml
    command: ["mongod", "--wiredTigerCacheSizeGB", "0.75"]
```

`nginx/backend.prod.conf`: add above `server {`

```nginx
map $request_uri $php_upstream {
    default                                 "app:9000";
    ~^/(admin|livewire|filament)(/|\?|$)     "app:9001";
}
```

and in `location ~ \.php$` delete the line `set $php_upstream "app:9000";` (the map now sets it). Keep
`resolver 127.0.0.11 ipv6=off valid=10s;` and `fastcgi_pass $php_upstream;`.

`php/fpm-pools.conf`: new file. Copy it verbatim from the repo.
