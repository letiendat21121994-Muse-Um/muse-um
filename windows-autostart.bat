@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0windows-autostart.ps1" %*
set "result=%ERRORLEVEL%"
if not "%result%"=="0" (
    >>"%~dp0windows-launcher.log" echo [%DATE% %TIME%] Windows launcher exited with code %result%.
    echo Windows launcher failed. See the windows-*-launcher.log or windows-launcher.log in "%~dp0". 1>&2
)
exit /b %result%
