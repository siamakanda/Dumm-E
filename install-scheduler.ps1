# Register (or remove) the hourly Dumm-E assignment worker with Windows Task Scheduler.
#
#   powershell -ExecutionPolicy Bypass -File .\install-scheduler.ps1
#   powershell -ExecutionPolicy Bypass -File .\install-scheduler.ps1 -Remove
param(
    [switch]$Remove
)

$ErrorActionPreference = "Stop"
$taskName = "Dumm-E Assignments"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$worker = Join-Path $root "run-scheduled.bat"

if ($Remove) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Host "Removed scheduled task '$taskName'."
    exit 0
}

if (-not (Test-Path $worker)) {
    throw "Worker not found: $worker"
}

$action = New-ScheduledTaskAction -Execute $worker -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) `
    -RepetitionInterval (New-TimeSpan -Hours 1) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -Description "Assign due Dumm-E rate decks (checks hourly, fires at 00:00 UTC)." `
    -Force | Out-Null

Write-Host "Installed '$taskName' - runs hourly; each run assigns decks that are due."
Write-Host "VPS equivalent (crontab):"
Write-Host "  0 * * * * cd /path/to/Dumm-E && .venv/bin/python dumm_e.py --run-scheduled >> logs/scheduler.log 2>&1"
