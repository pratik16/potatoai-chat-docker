# Backups and restore drills

Nightly, from host cron on the prod box:

```
pg_dump (docker exec potatoai_postgres) + mongodump of every Mongo DB (docker exec potatoai_mongodb)
  -> row/document counts before AND after the dump (counts.tsv + manifest.json)
  -> GUARD: refuse (exit 4, alert, upload nothing) if the data looks empty or far smaller than last night
  -> gpg-encrypt to the owner's PUBLIC key (the private key never lives on the box)
  -> upload with a put-only IAM user to a separate private bucket (manifest last = "set complete")
  -> ping the healthcheck URL (success, or /fail with the reason)
```

| File | What |
|---|---|
| `backup.sh` | The nightly job. Exit codes: 0 ok, 2 config, 3 dump, **4 guard refused**, 5 encrypt, 6 upload, 7 already running. Every non-zero exit alerts. |
| `restore.sh` | Downloads a set, decrypts, verifies SHA256SUMS, restores into **new** `restore_<id>` databases, recounts and compares with the manifest. Never overwrites an existing database. |
| `lib.sh` | Shared helpers. Needs only bash, docker, gpg, curl and coreutils; the AWS CLI runs from the `amazon/aws-cli` image. |
| `../localtest/tests/backup_drill.sh` | The full local drill (66 checks) against the localtest stack and SeaweedFS. |

What is **not** in these backups: Redis (sessions, queue, cache: transient), Caddy certificates
(re-issuable, but mind Let's Encrypt rate limits), media (already in the S3 uploads bucket),
and `.env.production` itself. Keep a copy of `.env.production` and of `backup.env` in your
password manager. Without `APP_KEY` and `MESSAGE_ENCRYPTION_KEY`, restored data you can read
may still be unusable.

## Owner runbook (prod)

Everything below is done by the owner. Nothing here is automated, and no step needs a secret in chat or git.
Placeholders: `<bucket>` (e.g. `potatoaihub-db-backups-<random>`), region `ap-southeast-2`.

### 1. Encryption key (on your own machine, never on the box)

```bash
gpg --quick-gen-key "PotatoAIHub Backups <backups@potatoaihub.com>" rsa4096 cert never   # set a passphrase
FPR=$(gpg --with-colons --list-keys backups@potatoaihub.com | awk -F: '/^fpr/{print $10; exit}')
gpg --quick-add-key "$FPR" rsa4096 encr never
gpg --armor --export backups@potatoaihub.com > backup-public.asc            # goes to the box
gpg --armor --export-secret-keys backups@potatoaihub.com > backup-PRIVATE.asc
```

Store `backup-PRIVATE.asc` and its passphrase **off the box**, in two places: your password
manager plus an offline copy (USB). Then delete the loose file. If you lose this key, every backup is unreadable.

On the box: `scp backup-public.asc potatoaihub:` then `gpg --import backup-public.asc`.
`gpg --list-secret-keys` on the box must print nothing. `backup.sh` logs a WARNING if it finds a private key there.

### 2. Bucket: private, versioned, 14-day expiry

Use a separate bucket, not the CloudFront uploads bucket. `backup.sh` refuses to run if
`BACKUP_BUCKET` equals the app's `AWS_BUCKET`.

```bash
aws s3api create-bucket --bucket <bucket> --region ap-southeast-2 \
  --create-bucket-configuration LocationConstraint=ap-southeast-2
aws s3api put-public-access-block --bucket <bucket> --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-versioning --bucket <bucket> --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket <bucket> --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
aws s3api put-bucket-lifecycle-configuration --bucket <bucket> --lifecycle-configuration file://lifecycle.json
```

`lifecycle.json`:

```json
{ "Rules": [
  { "ID": "expire-14d", "Status": "Enabled", "Filter": { "Prefix": "" },
    "Expiration": { "Days": 14 },
    "NoncurrentVersionExpiration": { "NoncurrentDays": 14 },
    "AbortIncompleteMultipartUpload": { "DaysAfterInitiation": 2 } },
  { "ID": "drop-expired-delete-markers", "Status": "Enabled", "Filter": { "Prefix": "" },
    "Expiration": { "ExpiredObjectDeleteMarker": true } }
] }
```

A backup is current for 14 days, then kept for 14 more as a noncurrent version. Versioning
means a stolen writer key can overwrite an object but cannot destroy the earlier version. At about 100 MB per night
this costs cents per month.

### 3. Put-only IAM user (the only AWS credential on the box)

Create IAM user `potatoaihub-backup-writer` with no console access and this one inline policy:

```json
{ "Version": "2012-10-17",
  "Statement": [ {
    "Sid": "PutBackupsOnly",
    "Effect": "Allow",
    "Action": ["s3:PutObject", "s3:AbortMultipartUpload"],
    "Resource": "arn:aws:s3:::<bucket>/potatoaihub/*"
  } ] }
```

It has no List, Get or Delete permissions, so a compromised box cannot read, enumerate or wipe old backups.
Create an access key and put it straight into `backup.env` (below). Don't save the CSV
anywhere in the repo. For restores, use your own admin profile, or a separate reader user with
`s3:GetObject` on `<bucket>/*` + `s3:ListBucket` on `<bucket>`. That reader lives **only on your machine**.

### 4. Alerts

Create a free check at healthchecks.io (period 1 day, grace 2 hours) and copy its ping URL.
It alerts on `/fail` **and** when no ping arrives at all (cron dead, box down), which a
failure hook alone cannot catch. Optionally add a Slack or Discord incoming-webhook URL as well.

### 5. `~/potatoaihub/backup.env` on the box (mode 600, not in git, NOT in `.env.production`)

Compose injects `.env.production` into app/queue/scheduler/websockets, and the backup key does not belong there.

```
BACKUP_BUCKET=
BACKUP_AWS_ACCESS_KEY_ID=
BACKUP_AWS_SECRET_ACCESS_KEY=
BACKUP_AWS_REGION=ap-southeast-2
BACKUP_GPG_RECIPIENT=backups@potatoaihub.com
BACKUP_HEALTHCHECK_URL=
BACKUP_ALERT_WEBHOOK_URL=
```

Then run `chmod 600 ~/potatoaihub/backup.env`. Prod defaults cover the rest: `PG_USER=potatoai`,
`PG_DB=potatoai_db`, `MONGO_DBS=auto` (every DB except admin/config/local), and state in
`~/potatoaihub/backup-state/`. The script reads `backup.env` itself and never sources or prints it.

### 6. First run, then cron

```bash
~/potatoaihub/docker/backup/backup.sh        # first run pulls amazon/aws-cli:2.22.35 (~130 MB)
# expect: BACKUP_ID=...  REMOTE=s3://<bucket>/potatoaihub/YYYY/MM/DD/<id>/  and a green healthcheck
```

Prerequisites: `ubuntu` is in the `docker` group, `gpg` and `curl` are installed, and there is free disk space
of about 2x the dump size in `~/potatoaihub/backup-state/work` (plaintext lives there only during the run).

`crontab -e` as `ubuntu`. Check the box's timezone with `timedatectl`; this line assumes UTC, so it runs at 03:30 Sydney (AEST) / 04:30 (AEDT):

```
30 17 * * * /home/ubuntu/potatoaihub/docker/backup/backup.sh >>/home/ubuntu/potatoaihub/backup-state/cron.log 2>&1
```

If the guard refuses because data was deleted **on purpose** (a big cleanup), check first, then run
once by hand with `BACKUP_FORCE=1`. The absolute checks (a `users` table with rows, and a main Mongo DB
holding documents) still apply even then.

### 7. Restore drill on real prod data (monthly; on your machine, not the box)

The private key never goes to the box, so the drill runs on your machine against the localtest
stack (`docker/localtest/up.ps1`). It restores into new `restore_<id>` databases next to the
localtest ones, compares every count, and drops them again:

```bash
AWS_PROFILE=<your-reader-profile> BACKUP_BUCKET=<bucket> \
  bash docker/backup/restore.sh --target localtest --latest --cleanup
# expect: "RESTORE OK: backup <id> restored and every table/collection count matches the manifest"
```

Leave out `--cleanup` to inspect the copy (for example `restore_<id>.users` in pgAdmin), then drop it by hand.
gpg asks for the key's passphrase once. Exit 6 means a count fell outside the manifest's
before/after range. That is a real finding; don't paper over it with `RESTORE_TOLERANCE_*`.

### 8. Real disaster recovery (outline)

On the new or repaired box, import the private key **temporarily**, run
`restore.sh --i-know-this-is-prod --backup <id>` (it still only creates `restore_*` databases),
then stop app/queue/scheduler/websockets. Rename in Postgres (`ALTER DATABASE potatoai_db RENAME TO
potatoai_db_old; ALTER DATABASE restore_<id> RENAME TO potatoai_db;`) and `mongorestore` with
`--nsFrom/--nsTo` back to the original Mongo names. Start the services, then remove the private key
again with `gpg --delete-secret-keys`. Do this deliberately; no script does the swap for you.

## Env names

| Name | Used by | Notes |
|---|---|---|
| `BACKUP_BUCKET` | backup, restore | private backup bucket, not `AWS_BUCKET` |
| `BACKUP_PREFIX` | backup, restore | default `potatoaihub` (must match the IAM policy path) |
| `BACKUP_AWS_ACCESS_KEY_ID` / `BACKUP_AWS_SECRET_ACCESS_KEY` | backup | put-only writer; the host's `AWS_*` is never used |
| `BACKUP_AWS_PROFILE` | backup | alternative to the key pair |
| `BACKUP_AWS_REGION` | backup | default `ap-southeast-2` |
| `BACKUP_GPG_RECIPIENT` | backup | public key in the box's keyring |
| `BACKUP_HEALTHCHECK_URL` / `BACKUP_ALERT_WEBHOOK_URL` | backup | contain secret tokens; passed to curl on stdin, never logged |
| `BACKUP_ENV_FILE` | backup | default `~/potatoaihub/backup.env` |
| `BACKUP_STATE_DIR` | backup | default `~/potatoaihub/backup-state` (last-good counts, log, lock) |
| `BACKUP_MIN_RATIO`, `BACKUP_GUARD_MIN_ROWS`, `BACKUP_GUARD_MIN_BYTES`, `BACKUP_GUARD_OBJECTS`, `BACKUP_REQUIRED_TABLE`, `BACKUP_REQUIRED_MONGO_DB`, `BACKUP_FORCE` | backup | guard tuning; defaults 0.5 / 10 / 64 KiB / users, credits, ledger, chats, messages / `users` / `potatoai_db` / 0 |
| `PG_CONTAINER`, `PG_USER`, `PG_DB`, `MONGO_CONTAINER`, `MONGO_DBS`, `MONGO_MAIN_DB` | backup | prod defaults shown above |
| `BACKUP_S3_ENDPOINT` | backup, restore | local SeaweedFS only; empty on prod |
| `RESTORE_PG_CONTAINER`, `RESTORE_MONGO_CONTAINER`, `RESTORE_TOLERANCE_PCT`, `RESTORE_TOLERANCE_ROWS` | restore | defaults `potatoai_postgres`, `potatoai_mongodb`, 0, 0 |

## Local drill

```bash
bash docker/localtest/tests/backup_drill.sh      # Git Bash; localtest must be up; ~2 minutes
```

It uses throwaway gpg keyrings, the `backupwriter` identity on SeaweedFS bucket
`localtest-backups`, and its own labelled, network-less Postgres/Mongo containers for the
"empty data dir" cases. It never restarts or empties `potatoai_postgres`, `potatoai_mongodb` or the
`potatoai_localtest` DBs, and it checks that at the end. It cleans up after itself; `KEEP=1` keeps
the temp dir and bucket objects.
