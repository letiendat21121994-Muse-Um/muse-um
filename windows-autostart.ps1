param(
    [ValidateSet('Register', 'Check', 'Watchdog', 'Relay', 'Panel', 'Backup')]
    [string]$Mode = 'Register'
)

$ErrorActionPreference = 'Stop'
$Repo = $PSScriptRoot
$Python = Join-Path $Repo '.venv\Scripts\python.exe'
$LogName = if ($Mode -in 'Watchdog', 'Relay', 'Panel', 'Backup') { "windows-$($Mode.ToLowerInvariant())-launcher.log" } else { 'windows-launcher.log' }
$LauncherLog = Join-Path $Repo $LogName

function Write-Launcher([string]$Message) {
    Add-Content -LiteralPath $LauncherLog -Encoding UTF8 -Value ("[{0:u}] [{1}] {2}" -f (Get-Date), $Mode, $Message)
    Write-Output $Message
}

function Invoke-Python([string]$Executable, [string[]]$Arguments, [switch]$Quiet) {
    $ErrorActionPreference = 'Continue'
    if ($Quiet) {
        & $Executable @Arguments 2>&1 | Out-Null
    } else {
        & $Executable @Arguments 2>&1 | Out-File -LiteralPath $LauncherLog -Encoding UTF8 -Append
    }
    return $LASTEXITCODE
}

try {
    Write-Launcher 'Starting Windows host launcher.'
    Set-Location -LiteralPath $Repo
    if ($Mode -eq 'Register') {
        $Identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
        $Principal = [System.Security.Principal.WindowsPrincipal]::new($Identity)
        if (-not $Principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)) {
            throw 'Run Register in an elevated Windows PowerShell as the host account.'
        }
        if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
            $Bootstrap = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue
            $Prefix = @('-3')
            if (-not $Bootstrap) {
                $Bootstrap = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue
                $Prefix = @()
            }
            if (-not $Bootstrap -or (Invoke-Python $Bootstrap.Source ($Prefix + @('-c', 'import sys; sys.exit(sys.version_info < (3, 12))'))) -ne 0) {
                throw 'Python 3.12+ not found. Install Python with the Windows launcher or add it to PATH.'
            }
            Write-Launcher 'Creating .venv.'
            if ((Invoke-Python $Bootstrap.Source ($Prefix + @('-m', 'venv', '.venv'))) -ne 0) {
                throw 'Cannot create .venv; check directory permissions and the Python installation.'
            }
        }
        if ((Invoke-Python $Python @('-c', 'import sys; sys.exit(sys.version_info < (3, 12))')) -ne 0) {
            throw 'The repo .venv cannot run Python 3.12+; move the broken .venv aside and run Register again.'
        }
        Write-Launcher 'Installing or verifying requirements.txt.'
        if ((Invoke-Python $Python @('-m', 'pip', '--quiet', '--disable-pip-version-check', 'install', '-r', 'requirements.txt') -Quiet) -ne 0) {
            throw 'Could not install requirements.txt; check package access and .venv permissions, then rerun Register.'
        }
    }
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        throw 'Missing .venv\Scripts\python.exe; run the Windows launcher in Register mode.'
    }
    $ActionMode = $Mode.ToLowerInvariant()
    if ($Mode -eq 'Register') { $ActionMode = 'check' }
    if ($Mode -eq 'Backup') {
        $Result = Invoke-Python $Python @('-u', '-m', 'relay.host_backup', 'create')
    } else {
        $Result = Invoke-Python $Python @('-u', '-m', 'tools.windows_host', $ActionMode)
    }
    if ($Result -ne 0) {
        Write-Launcher "Host ${ActionMode} failed (exit $Result); inspect the log above."
        exit $Result
    }

    if ($Mode -eq 'Register') {
        $Trigger = New-ScheduledTaskTrigger -AtStartup
        $TaskPrincipal = New-ScheduledTaskPrincipal -UserId $Identity.Name -LogonType S4U -RunLevel Limited
        $TaskSettings = @{
            StartWhenAvailable = $true
            MultipleInstances = 'IgnoreNew'
            AllowStartIfOnBatteries = $true
            DontStopIfGoingOnBatteries = $true
            ExecutionTimeLimit = (New-TimeSpan)
            RestartInterval = (New-TimeSpan -Minutes 1)
            RestartCount = 255
        }
        $Settings = New-ScheduledTaskSettingsSet @TaskSettings
        # Run the Python watchdog directly as the task action. Stopping the
        # task must terminate the watchdog itself so its kill-on-close job
        # takes Relay/Panel down with it; a PowerShell wrapper survived as
        # an orphan parent in the 2026-12-21 acceptance run and left
        # Relay/Panel running unmanaged. Re-run Register after updating
        # code so existing installs pick up this action.
        $Action = New-ScheduledTaskAction -Execute $Python -Argument '-u -m tools.windows_host watchdog' -WorkingDirectory $Repo
        Register-ScheduledTask -TaskName 'Muse-UM Watchdog' -Action $Action -Trigger $Trigger -Principal $TaskPrincipal -Settings $Settings -Force | Out-Null

        $BackupTriggers = @(
            (New-ScheduledTaskTrigger -AtLogOn -User $Identity.Name)
            (New-ScheduledTaskTrigger -Daily -At '03:00')
        )
        $BackupPrincipal = New-ScheduledTaskPrincipal -UserId $Identity.Name -LogonType Interactive -RunLevel Limited
        $BackupAction = New-ScheduledTaskAction -Execute (Join-Path $PSHOME 'powershell.exe') -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "{0}" -Mode Backup' -f $PSCommandPath) -WorkingDirectory $Repo
        $BackupSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
        Register-ScheduledTask -TaskName 'Muse-UM Backup' -Action $BackupAction -Trigger $BackupTriggers -Principal $BackupPrincipal -Settings $BackupSettings -Force | Out-Null

        # Separate manual deploy task, outside the watchdog job object:
        # a deploy launched through the Panel dies with the watchdog it
        # stops (2026-12-21). Muse Main writes deploy-request.json and
        # starts this task; tools/windows_deploy.ps1 does the rest.
        $DeployAction = New-ScheduledTaskAction -Execute (Join-Path $PSHOME 'powershell.exe') -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "{0}"' -f (Join-Path $Repo 'tools\windows_deploy.ps1')) -WorkingDirectory $Repo
        $DeploySettings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 15)
        Register-ScheduledTask -TaskName 'Muse-UM Deploy' -Action $DeployAction -Principal $TaskPrincipal -Settings $DeploySettings -Force | Out-Null

        foreach ($Component in 'Relay', 'Panel') {
            $OldTask = Get-ScheduledTask -TaskName "Muse-UM $Component" -ErrorAction SilentlyContinue
            if ($OldTask) {
                Disable-ScheduledTask -InputObject $OldTask | Out-Null
                Stop-ScheduledTask -InputObject $OldTask
            }
        }
        Start-ScheduledTask -TaskName 'Muse-UM Watchdog'
        Write-Launcher 'Registered and started Muse-UM Watchdog (runs at Windows boot without logon).'
        Write-Launcher 'Registered Muse-UM Backup (at logon and daily at 03:00).'
        Write-Launcher 'Registered Muse-UM Deploy (manual start only, outside the watchdog job).'
    }
    exit 0
} catch {
    try { Write-Launcher $_.Exception.Message } catch { [Console]::Error.WriteLine("Cannot write ${LogName}; check repo permissions.") }
    exit 2
}
