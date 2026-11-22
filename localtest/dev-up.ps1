# Leave localtest and go back to the normal dev stack
# (docker-compose.yml + docker-compose.override.yml, backend/.env, real AWS profile).
#
#   powershell -ExecutionPolicy Bypass -File docker\localtest\dev-up.ps1
#
# WARNING: the dev stack uses backend/.env, i.e. REAL S3, REAL Gmail SMTP and REAL
# AI keys. Testing there spends money and sends real email.

. "$PSScriptRoot\_common.ps1"
Assert-Docker

if (Test-LocaltestRunning) {
    Write-Step 'Stopping localtest (volumes kept)'
    Invoke-LtCompose down
}

Write-Step 'Starting the dev stack (docker compose up -d in docker/)'
Invoke-DevCompose up -d

Write-Host ''
Write-Host 'Dev stack is up (backend/.env - REAL providers, REAL email, REAL S3)' -ForegroundColor Yellow
Write-Host '  API (Laravel nginx)  http://localhost:8000'
Write-Host '  Web                  http://localhost:3000 (Vite)   container build: http://localhost:4200'
Write-Host '  Admin                http://localhost:8000/admin'
Write-Host '  Mailhog              http://localhost:8025   pgAdmin http://localhost:8080   mongo-express http://localhost:8081'
Write-Host '  Reverb               ws://localhost:6001'
Write-Host ''
