# localtest: a local test stack with no paid or production services

A repeatable local environment for testing each roadmap phase by hand and running
automated API tests **without spending money or sending real email**. It reuses the
dev containers (same images, same `potatoai_*` names, same Postgres/Mongo/Redis
volumes) but swaps everything that talks to the outside world for a local fake.

| Real service in dev (`backend/.env`) | Replaced in localtest by |
|---|---|
| OpenRouter / OpenAI / Anthropic / Gemini / Qwen / MiniMax | `fakeai`, a stdlib Python fake at `http://fakeai:8090` |
| Serper web search | `fakeai` `/serper/search` |
| Gmail SMTP | Mailhog (`mailhog:1025`, UI on :8025) |
| AWS S3 + CloudFront (via your `~/.aws` profile) | SeaweedFS S3 API (`seaweedfs:8333`, host :9000) |
| Stripe, reCAPTCHA, GitHub OAuth secret | empty or disabled |
| Postgres `potatoai_db`, Mongo `potatoai_db`, Redis DB 0/1 | `potatoai_localtest` DBs, Redis DB 2/3 |

> **Why SeaweedFS, not MinIO?** MinIO's images can no longer be pulled (`minio/minio`
> was removed from Docker Hub and `quay.io/minio/*` needs auth). SeaweedFS
> (`chrislusf/seaweedfs:3.97`, Apache-2.0) speaks the same S3 API the AWS SDK uses.

## Safety guarantees

1. **No internet from PHP.** `app`, `queue`, `scheduler` and `websockets` are only on
   `potatoai_localtest_internal`, a Docker network with `internal: true`: there is no
   route out and no external DNS. Even a leaked real key could not reach a provider.
   Containers that publish ports also join `potatoai_localtest_public`.
2. **Loopback only.** Every published port is bound to `127.0.0.1`, so the
   databases are not exposed to your LAN.
3. **No real AWS credentials.** The scripts pass `-f docker-compose.yml -f
   localtest/docker-compose.localtest.yml` explicitly, so `docker-compose.override.yml`
   (the `~/.aws` mount) is never loaded. `AWS_PROFILE` is forced empty.
4. **Localtest env, on the CLI and in FPM.** `APP_ENV=localtest` on the containers makes
   Laravel load `backend/.env.localtest`. PHP-FPM normally clears env vars, so
   `php/zz-localtest.conf` sets `clear_env = no`. `up.ps1` proves it with a raw FastCGI
   request (`scripts/fcgi_probe.py`) that must report `config('app.env') = localtest`.
5. **Separate config cache.** `APP_CONFIG_CACHE=/tmp/laravel-localtest-config.php`, so
   the dev stack's `bootstrap/cache/config.php` (real keys) is never read here, and a
   cache built here never leaks into dev.
6. **Guard before every write.** `scripts/guard.php` checks APP_ENV, the DB names,
   Redis indexes, fake provider keys, the fakeai URLs, Mailhog, the SeaweedFS endpoint,
   the empty Stripe secret, and no egress (DNS and TCP). `up`, `seed` and `reset` stop
   before migrating, seeding or dropping anything if a single check fails.
7. **Reset only drops literal localtest names** (`potatoai_localtest*`, Redis 2/3).
   The dev `potatoai_db` is never touched.
8. **Never production.** Nothing here reads `.env.production` or
   `docker-compose.prod.yml`.
9. **No secrets printed.** `make-env.ps1` copies `backend/.env` (keeping `APP_KEY` and
   `MESSAGE_ENCRYPTION_KEY`) and reports only counts. `backend/.env.localtest` is
   gitignored by backend's `.env.*` rule, and the script refuses to write it otherwise.

## Commands (Windows PowerShell 5.1, from the repo root)

```powershell
powershell -ExecutionPolicy Bypass -File docker\localtest\up.ps1             # start (stops dev first), migrate, seed
powershell -ExecutionPolicy Bypass -File docker\localtest\up.ps1 -RegenerateEnv   # also rebuild backend/.env.localtest from backend/.env
powershell -ExecutionPolicy Bypass -File docker\localtest\seed.ps1           # idempotent: users, credits, reference data
powershell -ExecutionPolicy Bypass -File docker\localtest\reset.ps1          # drop + recreate localtest DBs, empty bucket, migrate, seed
powershell -ExecutionPolicy Bypass -File docker\localtest\reset.ps1 -KeepFiles    # same, but keep uploaded files
powershell -ExecutionPolicy Bypass -File docker\localtest\down.ps1           # stop localtest (volumes kept)
powershell -ExecutionPolicy Bypass -File docker\localtest\dev-up.ps1         # stop localtest, start the normal dev stack
```

Handy one-offs:

```powershell
docker exec potatoai_app php /localtest/scripts/guard.php    # re-run the safety checks
docker exec potatoai_app php artisan tinker                  # runs against the localtest DB
```

After editing `fakeai/server.py`, recreate only that container. Never use
`compose restart`, which re-IPs containers so nginx 502s:

```powershell
cd docker
docker compose -p docker -f docker-compose.yml -f localtest/docker-compose.localtest.yml up -d --no-deps --force-recreate fakeai
```

If you recreate `app` alone, run `docker exec potatoai_nginx nginx -s reload` afterwards
(`up.ps1` already does).

## URLs

| What | URL |
|---|---|
| API (Laravel via nginx) | http://localhost:8000/api/auth/config |
| Web | http://localhost:3000. Run Vite yourself (`cd web; npm run dev`) with `/api` proxied to `http://localhost:8000`. Note that `web/.env.local` normally points the dev proxy at **production**, so use a localtest Vite mode. |
| Admin (Filament) | http://localhost:8000/admin (log in as `tester@localtest.dev`) |
| Mailhog | http://localhost:8025 |
| S3 API (browser image URLs) | http://127.0.0.1:9000/potatoai-localtest/&lt;key&gt; |
| S3 file browser | http://127.0.0.1:9001/buckets/potatoai-localtest/ |
| fakeai call log | http://127.0.0.1:8090/__calls (`POST /__reset` clears it) |
| pgAdmin / mongo-express | http://localhost:8080 / http://localhost:8081 |

`AWS_URL` is `http://127.0.0.1:9000/potatoai-localtest`. It uses **127.0.0.1, not
localhost**, on purpose: `ImageGenerationService::publicUrlFor()` refuses an image URL
whose host equals `APP_URL`'s host, and it compares host only, not port. Uploaded and
generated files load straight from SeaweedFS. Anonymous **read** of that one bucket is
allowed; anonymous list and write are denied (`seaweedfs/s3.json`). The S3 key/secret
`localtest` / `localtest-secret` exist only in this stack.

## Test accounts (password `Admin@321` for all)

| Email | State | Credits | Role |
|---|---|---|---|
| tester@localtest.dev | verified | 1000 | super_admin (can open /admin) |
| unverified@localtest.dev | **not** verified (login returns 403 `EMAIL_NOT_VERIFIED`) | 50 | user |
| broke@localtest.dev | verified | 0 (sending a message returns 402 `INSUFFICIENT_CREDITS`) | user |

`seed.ps1` resets these balances and passwords every time it runs. Users you register
through the UI get the normal signup credits, and their verification email shows up in
Mailhog with a link to `http://localhost:3000`.

## fakeai markers

Put a marker anywhere in your chat message:

| Marker | Effect |
|---|---|
| *(none)* | short reply echoing the first words of your prompt, plus a usage chunk (credits are billed) |
| `[fake:long]` | about 2,000 tokens streamed over about 10 s |
| `[fake:slow]` | 1 token per second for 60 s (for testing stop/abort and timeouts) |
| `[fake:think]` | a few `delta.reasoning` (thinking) chunks before the answer |
| `[fake:error]` | upstream HTTP 500 |
| `[fake:429]` | upstream HTTP 429 rate limit |
| `[fake:spend-limit]` | upstream HTTP 402 with an OpenRouter-style insufficient-credits body |
| `[fake:search]` | the freshness classifier says `needs_live=true`, so Serper runs and a `sources` event is sent |
| `[fake:code]` / `[fake:math]` / `[fake:type=translation]` | the Auto-routing classifier answers `coding` / `reasoning_math` / the given label (default `general`) |
| `[fake:image]` | forces an image reply (a 64x64 PNG data URL). Models containing `riverflow` or `image` get one automatically |
| `[fake:classifier-error]` | both classifiers return 500. The main reply is unaffected |
| `[fake:title-error]` / `[fake:title-slow]` | the automatic chat-title call (Phase 2, F030) returns 500 / takes 20 s. The reply is unaffected |

The chat-title call (`GenerateChatTitle`, system prompt starting "You write short titles for chat conversations.")
always answers `Fake Title <first 3 words of the first message>`, recorded with `mode: "title"`.
Chat records in `/__calls` also carry `system`, the first 4,000 characters of the system prompt
(used to check custom instructions reach the provider).

Error, slow and long markers apply only to the **main** completion, never to the
classifiers. Classifier prompts embed earlier turns, so only markers in the *current*
message count. JSON-mode requests (`response_format: json_schema`) get a minimal object
that satisfies the schema. New non-stream callers go in the `CLASSIFIERS` hook list in
`fakeai/server.py`.

For automated tests: `POST http://127.0.0.1:8090/__reset`, run the flow, then
`GET /__calls`, which lists `{path, model, stream, mode, marker, status}` per request.
`mode` is one of `chat`, `freshness_classifier`, `qtype_classifier`, `json_mode`,
`title`, `image` or `serper`.

## Not covered / limits

- **Direct-provider paths still fail, by design.** Qwen/DashScope and Gemini image or
  video generation, OpenAI image edits, and Google/GitHub OAuth call hard-coded hosts.
  In localtest they fail fast with a network error instead of spending money. Only the
  OpenRouter and Serper paths are faked.
- **Reverb (port 6001) is not published.** The websockets container is internal-only,
  and neither client uses Echo today.
- **`vendor/` comes from the shared `docker_vendor_data` volume.** `composer install`
  cannot run inside localtest (no internet), so run it in the dev stack after a
  `composer.lock` change.
- **Logs are shared.** Laravel logs go to the same `backend/storage/logs/` as dev.
- **Switching stacks recreates containers.** Localtest and dev share container names
  and the compose project name `docker`. `up.ps1` stops dev first and `dev-up.ps1`
  stops localtest first.

## Files

```
docker/localtest/
  docker-compose.localtest.yml   overlay: internal network, fakeai, seaweedfs, s3-init, env, loopback ports
  _common.ps1                    shared helpers (compose wrappers, waits, guard, psql)
  make-env.ps1                   backend/.env -> backend/.env.localtest (no values printed)
  up.ps1 seed.ps1 reset.ps1 down.ps1 dev-up.ps1
  fakeai/server.py               the OpenAI/OpenRouter + Serper fake
  php/zz-localtest.conf          PHP-FPM pool: clear_env = no
  seaweedfs/s3.json              S3 identities (local key + anonymous read on the bucket)
  scripts/bootstrap.php          boots Laravel and defines the guard
  scripts/guard.php              prints and enforces the safety checks
  scripts/seed.php               idempotent seed
  scripts/fpm-env.php, fcgi_probe.py   proves PHP-FPM itself sees APP_ENV=localtest
```
