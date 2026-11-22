# Stop the localtest stack. Data volumes (Postgres, Mongo, Redis, SeaweedFS) are kept.
#
#   powershell -ExecutionPolicy Bypass -File docker\localtest\down.ps1
#
# To return to normal development afterwards, run dev-up.ps1.

. "$PSScriptRoot\_common.ps1"
Assert-Docker

Write-Step 'Stopping localtest (volumes kept)'
Invoke-LtCompose down
Write-Ok 'localtest stopped'
Write-Host ''
Write-Host 'Nothing is running now. Next:'
Write-Host '  normal dev stack   powershell -File docker\localtest\dev-up.ps1'
Write-Host '  localtest again    powershell -File docker\localtest\up.ps1'
