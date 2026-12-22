# Muse-UM host deploy, run by the separate "Muse-UM Deploy" scheduled task.
#
# Why a separate task: a deploy script launched through the Panel invoke
# channel runs inside the watchdog's kill-on-close job object, so stopping
# the watchdog kills the deploy script itself before it can copy code or
# restart anything (2026-12-21 Panel UI deploy, twice). Task Scheduler
# starts this script outside that job, so it survives the watchdog stop.
#
# Flow: Muse Main uploads/extracts the new code to a staging directory
# next to the repo, writes deploy-request.json {"staging_dir": "..."} in
# the repo, then starts this task. This script backs up state, stops the
# watchdog, copies code (never state/config/secrets/logs), restarts the
# watchdog and verifies /health. Every step is logged to deploy-*.log.
param(
    [string]$RequestFile = ''
)

$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
if (-not $RequestFile) { $RequestFile = Join-Path $Repo 'deploy-request.json' }
$Log = Join-Path $Repo ('deploy-{0:yyyyMMdd-HHmmss}.log' -f (Get-Date))

function Write-Deploy([string]$Message) {
    Add-Content -LiteralPath $Log -Encoding UTF8 -Value ("[{0:u}] {1}" -f (Get-Date), $Message)
    Write-Output $Message
}

$WatchdogStopped = $false
try {
    $Request = Get-Content -Raw -LiteralPath $RequestFile | ConvertFrom-Json
    $Staging = [System.IO.Path]::GetFullPath([string]$Request.staging_dir)
    $Parent = [System.IO.Path]::GetFullPath((Split-Path -Parent $Repo))
    if (-not $Staging.StartsWith($Parent + [System.IO.Path]::DirectorySeparatorChar)) {
        throw "Staging directory must sit next to the repo under $Parent."
    }
    $RepoFull = [System.IO.Path]::GetFullPath($Repo)
    if ($Staging -eq $RepoFull -or
        $Staging.StartsWith($RepoFull + [System.IO.Path]::DirectorySeparatorChar)) {
        throw 'Staging directory must not be the repo or inside it.'
    }
    foreach ($Marker in 'relay\main.py', 'app\static\index.html', 'tools\windows_host.py') {
        if (-not (Test-Path -LiteralPath (Join-Path $Staging $Marker) -PathType Leaf)) {
            throw "Staging directory is missing $Marker; refusing to deploy."
        }
    }
    Write-Deploy "Deploying from $Staging to $Repo."

    $Python = Join-Path $Repo '.venv\Scripts\python.exe'
    Write-Deploy 'Creating state backup before deploy.'
    & $Python -u -m relay.host_backup create 2>&1 |
        ForEach-Object { Write-Deploy ([string]$_) }
    if ($LASTEXITCODE -ne 0) { throw 'State backup failed; deploy aborted before stopping anything.' }

    Write-Deploy 'Stopping Muse-UM Watchdog.'
    $Watchdog = Get-ScheduledTask -TaskName 'Muse-UM Watchdog' -ErrorAction SilentlyContinue
    if ($Watchdog -and $Watchdog.State -eq 'Running') {
        Stop-ScheduledTask -TaskName 'Muse-UM Watchdog'
    } else {
        Write-Deploy 'Watchdog was not running; continuing (rescue deploy).'
    }
    $WatchdogStopped = $true
    $StopDeadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $StopDeadline) {
        $State = (Get-ScheduledTask -TaskName 'Muse-UM Watchdog' -ErrorAction SilentlyContinue).State
        if ($State -ne 'Running') { break }
        Start-Sleep -Seconds 2
    }
    if ((Get-ScheduledTask -TaskName 'Muse-UM Watchdog' -ErrorAction SilentlyContinue).State -eq 'Running') {
        throw 'Watchdog did not stop within 30s; deploy aborted.'
    }
    Start-Sleep -Seconds 2

    Write-Deploy 'Copying code (state, config, secrets and logs excluded).'
    & robocopy $Staging $Repo /E /R:1 /W:1 /NFL /NDL /NJH /NJS `
        /XD .venv node_modules .git __pycache__ `
        /XF windows-host.json relay-state.json relay-state.json.v1.bak `
            deploy-request.json windows-watchdog-status.json `
            windows-watchdog-status.tmp windows-watchdog.lock `
            .env .env.* session.json session.json.bak-* account.token `
            token-key root-id room-queue.jsonl daemon-status.json `
            daemon.sock daemon.pid room-watch-state.json hooks.disabled `
            .relay-state.json.* *.log *.crt *.key | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "Robocopy failed with exit code $LASTEXITCODE." }
    Write-Deploy "Copy finished (robocopy exit $LASTEXITCODE)."

    Write-Deploy 'Starting Muse-UM Watchdog.'
    Start-ScheduledTask -TaskName 'Muse-UM Watchdog'
    $WatchdogStopped = $false

    $Config = Get-Content -Raw -LiteralPath (Join-Path $Repo 'windows-host.json') | ConvertFrom-Json
    $HealthUrl = ([string]$Config.MUSE_UM_RELAY_URL).TrimEnd('/') + '/health'
    $Deadline = (Get-Date).AddSeconds(90)
    $Healthy = $false
    $RetriedStart = $false
    while ((Get-Date) -lt $Deadline) {
        try {
            $Health = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 5
            if ($Health.status -eq 'ok' -and $Health.panel_online) { $Healthy = $true; break }
        } catch {
            # Relay not up yet; fall through to the sleep/retry below.
        }
        if (-not $RetriedStart -and (Get-Date) -gt $Deadline.AddSeconds(-60)) {
            $RetriedStart = $true
            Write-Deploy 'Health not up yet; starting watchdog once more.'
            try { Start-ScheduledTask -TaskName 'Muse-UM Watchdog' } catch {
                Write-Deploy ("Watchdog start retry failed: " + $_.Exception.Message)
            }
        }
        Start-Sleep -Seconds 3
    }
    if (-not $Healthy) { throw "Relay health did not recover within 90s at $HealthUrl." }
    Write-Deploy "Deploy OK: health ok, panel_online true, accounts=$($Health.accounts), rooms=$($Health.rooms)."
    Remove-Item -LiteralPath $RequestFile -Force -ErrorAction SilentlyContinue
    exit 0
} catch {
    Write-Deploy ("Deploy FAILED: " + $_.Exception.Message)
    Remove-Item -LiteralPath $RequestFile -Force -ErrorAction SilentlyContinue
    if ($WatchdogStopped) {
        Write-Deploy 'Restarting Muse-UM Watchdog after failure.'
        try { Start-ScheduledTask -TaskName 'Muse-UM Watchdog' } catch {
            Write-Deploy ("Watchdog restart also failed: " + $_.Exception.Message)
        }
    }
    exit 2
}
