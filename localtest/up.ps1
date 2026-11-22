# Bring up the PotatoAIHub LOCALTEST stack (local only, no paid or production services).
#
#   powershell -ExecutionPolicy Bypass -File docker\localtest\up.ps1 [-RegenerateEnv] [-SkipSeed]
#
# 1. generate backend/.env.localtest if missing (or -RegenerateEnv)
# 2. stop the dev stack if it is running (container names are shared)
# 3. check host ports, start localtest, wait for health
# 4. safety guard -> create potatoai_localtest -> migrate -> seed
param(
    [switch]$RegenerateEnv,
    [switch]$SkipSeed
)

. "$PSScriptRoot\_common.ps1"
Assert-Docker

if ($RegenerateEnv -or -not (Test-Path $script:EnvLocal)) {
    Write-Step 'Generating backend/.env.localtest'
    & "$PSScriptRoot\make-env.ps1"
    if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne $null) { Stop-Lt 'make-env.ps1 failed' }
} else {
    $envSrc = Join-Path $script:BackendDir '.env'
    if ((Get-Item $envSrc).LastWriteTime -gt (Get-Item $script:EnvLocal).LastWriteTime) {
        Write-Warn2 'backend/.env is newer than backend/.env.localtest. Run up.ps1 -RegenerateEnv to pick up new keys.'
    }
}

if (Test-DevRunning) {
    Write-Step 'Dev stack is running - stopping it (volumes are kept)'
    Invoke-DevCompose down
}
# A stray dev frontend container would keep :4200 and is not part of localtest.
& docker rm -f potatoai_frontend *> $null

if (-not (Test-LocaltestRunning)) {
    Write-Step 'Checking host ports'
    Assert-PortsFree
}

Write-Step 'Starting localtest containers'
Invoke-LtCompose up -d

Write-Step 'Waiting for services'
foreach ($c in @('potatoai_postgres', 'potatoai_mongodb', 'potatoai_redis', 'potatoai_fakeai', 'potatoai_seaweedfs', 'potatoai_app', 'potatoai_nginx')) {
    Wait-ContainerHealthy $c 180
    Write-Ok "$c ready"
}
Wait-ContainerExitOk 'potatoai_s3_init' 180
Write-Ok 'bucket potatoai-localtest ready'

Invoke-Guard
Assert-FpmEnv
Initialize-LtDatabase
if ($SkipSeed) {
    Write-Step 'php artisan migrate --force'
    Invoke-Native exec potatoai_app php artisan config:clear
    Invoke-Native exec potatoai_app php artisan migrate --force
} else {
    Invoke-LtMigrateAndSeed
}

Update-NginxUpstream
Write-Step 'Waiting for http://localhost:8000/api/auth/config'
Wait-Http 'http://localhost:8000/api/auth/config' 90
Write-Ok 'API answers'

Show-LtUrls
