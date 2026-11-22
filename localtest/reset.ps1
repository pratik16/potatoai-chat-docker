# Wipe and rebuild ONLY the localtest data: Postgres DB potatoai_localtest, the
# potatoai_localtest* Mongo databases, Redis DBs 2 and 3, the S3 bucket contents
# and the fakeai call log; then migrate and seed.
#
#   powershell -ExecutionPolicy Bypass -File docker\localtest\reset.ps1 [-KeepFiles]
#
# The dev databases (potatoai_db, Redis 0/1) are never touched: every name below
# is a literal, not read from any env file.
param([switch]$KeepFiles)

. "$PSScriptRoot\_common.ps1"
Assert-Docker
if (-not (Test-LocaltestRunning)) { Stop-Lt 'localtest stack is not running. Run up.ps1 first.' }

# The guard proves the running app is the localtest one before anything is dropped.
Invoke-Guard

Write-Step 'Dropping Postgres database potatoai_localtest'
Invoke-Psql 'DROP DATABASE IF EXISTS potatoai_localtest WITH (FORCE);' | Out-Null
Write-Ok 'dropped'

Write-Step 'Dropping Mongo databases potatoai_localtest*'
$js = "['potatoai_localtest','potatoai_localtest_communication','potatoai_localtest_interview_prep','potatoai_localtest_remote_listen'].forEach(function (n) { db.getSiblingDB(n).dropDatabase(); print('dropped ' + n); });"
$js | & docker exec -i potatoai_mongodb mongosh --quiet
if ($LASTEXITCODE -ne 0) { Stop-Lt 'mongosh drop failed' }

Write-Step 'Flushing Redis DB 2 and 3 (dev uses 0 and 1)'
Invoke-Native exec potatoai_redis redis-cli -n 2 FLUSHDB
Invoke-Native exec potatoai_redis redis-cli -n 3 FLUSHDB

if (-not $KeepFiles) {
    Write-Step 'Emptying S3 bucket potatoai-localtest'
    # (fs.rm -r on /buckets/... is a silent no-op in SeaweedFS 3.97; s3.bucket.delete works.)
    's3.bucket.delete -name potatoai-localtest' | & docker exec -i potatoai_seaweedfs weed shell -master=seaweedfs:9333 -filer=seaweedfs:8888 *> $null
    Invoke-LtCompose up -d --force-recreate s3-init
    Wait-ContainerExitOk 'potatoai_s3_init' 120
    Write-Ok 'bucket recreated empty'
}

Write-Step 'Clearing fakeai call log'
try { Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8090/__reset' | Out-Null; Write-Ok 'cleared' } catch { Write-Warn2 'fakeai not reachable' }

Initialize-LtDatabase
Invoke-LtMigrateAndSeed
Update-NginxUpstream
Show-LtUrls
