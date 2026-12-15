param(
    [ValidateSet('Register', 'Relay', 'Panel', 'Backup')]
    [string]$Mode = 'Register'
)

$ErrorActionPreference = 'Stop'
$Repo = $PSScriptRoot
$Python = Join-Path $Repo '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw 'Create the Windows .venv and install requirements first (see QUICKSTART.md).'
}

if ($Mode -eq 'Backup') {
    Set-Location -LiteralPath $Repo
    $ErrorActionPreference = 'Continue'
    & $Python -m relay.host_backup create
    exit $LASTEXITCODE
}

$Config = Get-Content -LiteralPath (Join-Path $Repo 'windows-host.json') -Encoding UTF8 -Raw | ConvertFrom-Json
$Address = $null
if ($Config.RELAY_HOST -notmatch '^100\.\d{1,3}\.\d{1,3}\.\d{1,3}$' -or
    -not [System.Net.IPAddress]::TryParse($Config.RELAY_HOST, [ref]$Address) -or
    $Address.ToString() -ne $Config.RELAY_HOST -or
    $Address.GetAddressBytes()[1] -lt 64 -or $Address.GetAddressBytes()[1] -gt 127) {
    throw 'Set RELAY_HOST in windows-host.json to the host Tailscale IPv4 address (tailscale ip -4).'
}
$Port = 8000
if ($null -ne $Config.RELAY_PORT -and
    (-not [int]::TryParse($Config.RELAY_PORT, [ref]$Port) -or $Port -lt 1 -or $Port -gt 65535)) {
    throw 'RELAY_PORT must be an integer from 1 to 65535.'
}

if ($Mode -eq 'Register') {
    $User = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
    $Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
    $Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan) `
        -RestartInterval (New-TimeSpan -Minutes 1) -RestartCount 255
    foreach ($Component in 'Relay', 'Panel') {
        $Action = New-ScheduledTaskAction -Execute (Join-Path $PSHOME 'powershell.exe') `
            -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "{0}" -Mode {1}' -f $PSCommandPath, $Component) `
            -WorkingDirectory $Repo
        Register-ScheduledTask -TaskName "Muse-UM $Component" -Action $Action -Trigger $Trigger `
            -Principal $Principal -Settings $Settings -Force | Out-Null
    }
    $DailyTrigger = New-ScheduledTaskTrigger -Daily -At '03:00'
    $BackupAction = New-ScheduledTaskAction -Execute (Join-Path $PSHOME 'powershell.exe') `
        -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "{0}" -Mode Backup' -f $PSCommandPath) `
        -WorkingDirectory $Repo
    $BackupSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName 'Muse-UM Backup' -Action $BackupAction -Trigger @($Trigger, $DailyTrigger) `
        -Principal $Principal -Settings $BackupSettings -Force | Out-Null
    Write-Output 'Registered Muse-UM Relay, Muse-UM Panel and daily Muse-UM Backup.'
    exit 0
}

Set-Location -LiteralPath $Repo
$env:RELAY_HOST = $Address.ToString()
$env:RELAY_PORT = [string]$Port
$env:RELAY_ALLOW_PUBLIC_BIND = '0'
$env:MUSE_UM_RELAY_URL = 'http://{0}:{1}' -f $env:RELAY_HOST, $Port
if ($Config.MUSE_UM_RELAY_URL) { $env:MUSE_UM_RELAY_URL = $Config.MUSE_UM_RELAY_URL }
$env:NO_PROXY = "$env:NO_PROXY,$env:RELAY_HOST".TrimStart(',')
if ($Config.RELAY_STATE_FILE) { $env:RELAY_STATE_FILE = $Config.RELAY_STATE_FILE }
if ($Config.RELAY_HISTORY_LIMIT) { $env:RELAY_HISTORY_LIMIT = $Config.RELAY_HISTORY_LIMIT }
foreach ($Name in 'RELAY_WEB_ORIGIN', 'RELAY_WEB_ALLOW_HTTP', 'RELAY_PANEL_KEY', 'RELAY_INVOKE_KEY', 'RELAY_TLS_CERT', 'RELAY_TLS_KEY') {
    if ($Config.$Name) { [Environment]::SetEnvironmentVariable($Name, [string]$Config.$Name, 'Process') }
}
if ($Config.MUSE_UM_ROOT_DIR) { $env:MUSE_UM_ROOT_DIR = $Config.MUSE_UM_ROOT_DIR }

$Module = if ($Mode -eq 'Relay') { 'relay.main' } else { 'app.panel' }
$LogFile = Join-Path $Repo ("windows-" + $Mode.ToLowerInvariant() + ".log")
$ErrorActionPreference = 'Continue'
& $Python -u -m $Module >> $LogFile 2>&1
exit $LASTEXITCODE
