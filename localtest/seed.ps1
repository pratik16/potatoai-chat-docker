# Idempotent seed of the localtest database (test users, credits, reference data).
#
#   powershell -ExecutionPolicy Bypass -File docker\localtest\seed.ps1
#
# Safe to run any number of times: users are upserted, passwords reset to Admin@321,
# credit balances reset to 1000 / 50 / 0.

. "$PSScriptRoot\_common.ps1"
Assert-Docker
if (-not (Test-LocaltestRunning)) { Stop-Lt 'localtest stack is not running. Run up.ps1 first.' }

Invoke-Guard
Write-Step 'Seeding'
Invoke-Native exec potatoai_app php /localtest/scripts/seed.php
Show-LtUrls
