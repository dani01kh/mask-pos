param([string]$OutputPath = 'release\MaskPOS-Update-Recovery.cmd')
$ErrorActionPreference = 'Stop'
$header = @'
@echo off
setlocal
set "MASKPOS_RECOVERY_SCRIPT=%~f0"
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -STA -Command "$ErrorActionPreference = 'Stop'; $parts = [regex]::Split([IO.File]::ReadAllText($env:MASKPOS_RECOVERY_SCRIPT), '(?m)^::MASKPOS-(RECOVERY|INSTALLER)\r?$'); & ([scriptblock]::Create($parts[2])) -InstallerScript $parts[4]"
set "MASKPOS_RECOVERY_EXIT=%ERRORLEVEL%"
echo.
pause
exit /b %MASKPOS_RECOVERY_EXIT%
'@
$recovery = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'recover_maskpos_update.ps1') -Raw
$installer = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'install_maskpos_update.ps1') -Raw
$target = [IO.Path]::GetFullPath($OutputPath)
New-Item -ItemType Directory -Path ([IO.Path]::GetDirectoryName($target)) -Force | Out-Null
$content = "$header`r`n::MASKPOS-RECOVERY`r`n$recovery`r`n::MASKPOS-INSTALLER`r`n$installer"
[IO.File]::WriteAllText($target, ($content -replace '\r?\n', "`r`n"), [Text.Encoding]::ASCII)
Write-Host "Created $target"
