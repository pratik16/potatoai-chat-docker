# Shared helpers for the localtest scripts. Dot-source it:  . "$PSScriptRoot\_common.ps1"
# Windows PowerShell 5.1 compatible (no &&, no ?:, no ??).
#
# LOCAL ONLY. Nothing here reads .env.production or docker-compose.prod.yml.

$ErrorActionPreference = 'Continue'   # native stderr (compose progress) must not throw

$script:LtDir      = $PSScriptRoot
$script:DockerDir  = Split-Path $PSScriptRoot -Parent
$script:RootDir    = Split-Path $script:DockerDir -Parent
$script:BackendDir = Join-Path $script:RootDir 'backend'
$script:EnvLocal   = Join-Path $script:BackendDir '.env.localtest'
$script:Project    = 'docker'   # same project name the dev stack uses (named after docker/)

$script:LtCompose = @(
    'compose', '-p', $script:Project, '--project-directory', $script:DockerDir,
    '-f', (Join-Path $script:DockerDir 'docker-compose.yml'),
    '-f', (Join-Path $script:LtDir 'docker-compose.localtest.yml')
)
# Dev = the default file pair (docker-compose.yml + docker-compose.override.yml).
$script:DevCompose = @(
    'compose', '-p', $script:Project, '--project-directory', $script:DockerDir,
    '-f', (Join-Path $script:DockerDir 'docker-compose.yml'),
    '-f', (Join-Path $script:DockerDir 'docker-compose.override.yml')
)

# Host ports the localtest stack publishes (all on 127.0.0.1).
$script:LtPorts = [ordered]@{
    8000 = 'nginx (Laravel API)'; 5432 = 'postgres'; 27017 = 'mongodb'; 6379 = 'redis'
    1025 = 'mailhog smtp'; 8025 = 'mailhog ui'; 8080 = 'pgadmin'; 8081 = 'mongo-express'
    8090 = 'fakeai'; 9000 = 'seaweedfs s3'; 9001 = 'seaweedfs file browser'
}

function Write-Step([string]$msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Write-Ok([string]$msg)   { Write-Host "    $msg" -ForegroundColor Green }
function Write-Warn2([string]$msg){ Write-Host "    $msg" -ForegroundColor Yellow }

function Stop-Lt([string]$msg) {
    Write-Host "ERROR: $msg" -ForegroundColor Red
    exit 1
}

# These three deliberately have NO param() block and use $args: in an advanced
# function PowerShell would bind a passed "-d" to the -Debug common parameter
# (so `up -d` silently became an attached `up`).
function Invoke-Native {
    # Runs docker with the given args, stops with a readable error on non-zero exit.
    $dockerArgs = @($args)
    & docker @dockerArgs
    if ($LASTEXITCODE -ne 0) { Stop-Lt "docker $($dockerArgs -join ' ') failed (exit $LASTEXITCODE)" }
}

function Invoke-LtCompose {
    $all = @($script:LtCompose) + @($args)
    & docker @all
    if ($LASTEXITCODE -ne 0) { Stop-Lt "docker compose (localtest) $($args -join ' ') failed (exit $LASTEXITCODE)" }
}

function Invoke-DevCompose {
    $all = @($script:DevCompose) + @($args)
    & docker @all
    if ($LASTEXITCODE -ne 0) { Stop-Lt "docker compose (dev) $($args -join ' ') failed (exit $LASTEXITCODE)" }
}

function Assert-Docker {
    & docker info --format '{{.ServerVersion}}' *> $null
    if ($LASTEXITCODE -ne 0) { Stop-Lt 'Docker is not running. Start Docker Desktop first.' }
}

function Get-NetworkContainerCount([string]$network) {
    $out = & docker network inspect $network --format '{{len .Containers}}' 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $out) { return 0 }
    return [int]$out
}

function Test-LocaltestRunning {
    return (Get-NetworkContainerCount 'potatoai_localtest_internal') -gt 0
}

function Test-DevRunning {
    return (Get-NetworkContainerCount 'docker_potatoai_network') -gt 0
}

function Assert-EnvLocalIgnored {
    & git -C $script:BackendDir check-ignore -q .env.localtest
    if ($LASTEXITCODE -ne 0) { Stop-Lt 'backend/.env.localtest is NOT gitignored by the backend repo. Refusing to write it.' }
}

function Assert-PortsFree {
    # A port is a conflict if something other than Docker Desktop listens on it,
    # or if a Docker container that is not part of this stack publishes it.
    $ours = @('potatoai_nginx','potatoai_postgres','potatoai_mongodb','potatoai_redis','potatoai_mailhog',
              'potatoai_pgadmin','potatoai_mongo_express','potatoai_fakeai','potatoai_seaweedfs')
    $dockerProcs = @('com.docker.backend','com.docker.proxy','vpnkit','wslrelay','docker-proxy','com.docker.vpnkit')
    $conflicts = @()
    foreach ($p in $script:LtPorts.Keys) {
        $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $p -ErrorAction SilentlyContinue)
        foreach ($l in $listeners) {
            $proc = (Get-Process -Id $l.OwningProcess -ErrorAction SilentlyContinue).ProcessName
            if ($proc -and ($dockerProcs -notcontains $proc)) {
                $conflicts += "port $p ($($script:LtPorts[$p])) is used by process '$proc' (pid $($l.OwningProcess))"
            }
        }
        $names = @(& docker ps --filter "publish=$p" --format '{{.Names}}' 2>$null) | Where-Object { $_ }
        foreach ($n in $names) {
            if ($ours -notcontains $n) { $conflicts += "port $p ($($script:LtPorts[$p])) is published by container '$n'" }
        }
    }
    if ($conflicts.Count -gt 0) {
        $conflicts | ForEach-Object { Write-Host "    $_" -ForegroundColor Red }
        Stop-Lt 'Free the ports above (or stop those containers) and run again.'
    }
}

function Wait-ContainerHealthy([string]$name, [int]$timeoutSec = 120) {
    $deadline = (Get-Date).AddSeconds($timeoutSec)
    while ((Get-Date) -lt $deadline) {
        $state = & docker inspect $name --format '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' 2>$null
        if ($LASTEXITCODE -eq 0 -and $state) {
            $parts = $state.Split('|')
            if ($parts[0] -eq 'running' -and ($parts[1] -eq 'healthy' -or $parts[1] -eq 'none')) { return }
        }
        Start-Sleep -Seconds 2
    }
    Stop-Lt "$name did not become healthy within ${timeoutSec}s (docker logs $name)"
}

function Wait-ContainerExitOk([string]$name, [int]$timeoutSec = 180) {
    $deadline = (Get-Date).AddSeconds($timeoutSec)
    while ((Get-Date) -lt $deadline) {
        $state = & docker inspect $name --format '{{.State.Status}}|{{.State.ExitCode}}' 2>$null
        if ($LASTEXITCODE -eq 0 -and $state) {
            $parts = $state.Split('|')
            if ($parts[0] -eq 'exited') {
                if ($parts[1] -eq '0') { return }
                Stop-Lt "$name exited with code $($parts[1]) (docker logs $name)"
            }
        }
        Start-Sleep -Seconds 2
    }
    Stop-Lt "$name did not finish within ${timeoutSec}s (docker logs $name)"
}

function Wait-Http([string]$url, [int]$timeoutSec = 90) {
    $deadline = (Get-Date).AddSeconds($timeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 5
            if ($r.StatusCode -ge 200 -and $r.StatusCode -lt 400) { return }
        } catch { }
        Start-Sleep -Seconds 2
    }
    Stop-Lt "$url did not answer within ${timeoutSec}s"
}

function Invoke-Guard {
    Write-Step 'Safety guard (APP_ENV, DB names, fake keys, no internet egress)'
    & docker exec potatoai_app php /localtest/scripts/guard.php
    if ($LASTEXITCODE -ne 0) { Stop-Lt 'Guard failed. Nothing was migrated or seeded.' }
}

function Assert-FpmEnv {
    # The guard runs on the CLI. This proves a real PHP-FPM worker (what nginx uses)
    # also resolves config('app.env') === 'localtest', via a raw FastCGI request.
    # Both pools (A04, docker/php/fpm-pools.conf): 9000 = chat/API, 9001 = admin panel.
    Write-Step 'PHP-FPM sees APP_ENV=localtest (FastCGI probe, both pools)'
    $scripts = Join-Path $script:LtDir 'scripts'
    foreach ($port in @(9000, 9001)) {
        $json = & docker run --rm --network potatoai_localtest_internal -v "${scripts}:/p:ro" python:3.12-alpine `
            python /p/fcgi_probe.py app $port /localtest/scripts/fpm-env.php
        try { $r = $json | ConvertFrom-Json } catch { $r = $null }
        if ($null -eq $r -or $r.config_app_env -ne 'localtest' -or $r.db -ne 'potatoai_localtest' -or -not $r.openrouter_base_url_is_fakeai) {
            Stop-Lt "PHP-FPM pool on :$port is not running with the localtest config (got: $json)"
        }
        Write-Ok ":$port sapi=$($r.sapi) config('app.env')=$($r.config_app_env) db=$($r.db)"
    }
}

function Invoke-Psql([string]$sql) {
    # SQL goes in on stdin so PowerShell 5.1 never mangles embedded quotes.
    $out = $sql | & docker exec -i potatoai_postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres -tA'
    if ($LASTEXITCODE -ne 0) { Stop-Lt "psql failed: $sql" }
    return $out
}

function Initialize-LtDatabase {
    Write-Step 'Postgres database potatoai_localtest'
    $exists = Invoke-Psql "SELECT 1 FROM pg_database WHERE datname = 'potatoai_localtest';"
    if (($exists | Out-String).Trim() -eq '1') {
        Write-Ok 'exists'
    } else {
        Invoke-Psql 'CREATE DATABASE potatoai_localtest;' | Out-Null
        Write-Ok 'created'
    }
}

function Invoke-LtMigrateAndSeed {
    Write-Step 'php artisan config:clear (localtest cache path only)'
    Invoke-Native exec potatoai_app php artisan config:clear
    Write-Step 'php artisan migrate --force (inside potatoai_app, APP_ENV=localtest)'
    Invoke-Native exec potatoai_app php artisan migrate --force
    Write-Step 'Seed test users and reference data'
    Invoke-Native exec potatoai_app php /localtest/scripts/seed.php
}

function Update-NginxUpstream {
    # nginx resolves `app` once at start; after app is recreated it would 502.
    # A reload re-resolves without re-IPing anything (never `compose restart`).
    & docker exec potatoai_nginx nginx -s reload *> $null
}

function Show-LtUrls {
    Write-Host ''
    Write-Host 'PotatoAIHub LOCALTEST is up (no internet egress for PHP containers)' -ForegroundColor Green
    Write-Host '  API (Laravel nginx)    http://localhost:8000/api/auth/config'
    Write-Host '  Web (run Vite)         http://localhost:3000   (cd web; npm run dev, proxying /api to :8000)'
    Write-Host '  Admin (Filament)       http://localhost:8000/admin   tester@localtest.dev'
    Write-Host '  Mailhog                http://localhost:8025'
    Write-Host '  S3 (SeaweedFS) API     http://127.0.0.1:9000/potatoai-localtest/<key>'
    Write-Host '  S3 file browser        http://127.0.0.1:9001/buckets/potatoai-localtest/'
    Write-Host '  Fake AI call log       http://127.0.0.1:8090/__calls   (POST /__reset clears)'
    Write-Host '  pgAdmin                http://localhost:8080      mongo-express  http://localhost:8081'
    Write-Host '  Test users (password Admin@321):'
    Write-Host '    tester@localtest.dev      verified, 1000 credits, super_admin'
    Write-Host '    unverified@localtest.dev  not verified'
    Write-Host '    broke@localtest.dev       verified, 0 credits'
    Write-Host ''
}
