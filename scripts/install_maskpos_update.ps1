param(
 [Parameter(Mandatory=$true)][string]$PackageZip,
 [Parameter(Mandatory=$true)][string]$AppDir,
 [Parameter(Mandatory=$true)][string]$RestartExe,
 [Parameter(Mandatory=$true)][int]$ParentPid,
 [Parameter(Mandatory=$true)][string]$LogPath,
 [Parameter(Mandatory=$true)][string]$ResultPath,
 [switch]$NonInteractive, [switch]$ShowFailureDialog, [string]$ExpectedVersion,
 [Parameter(Mandatory=$true)][string]$ExpectedSha256
)
$ErrorActionPreference = 'Stop'
function Write-State([string]$State, [string]$Message) {
 @{state=$State; status=$State; message=$Message} | ConvertTo-Json | Set-Content -LiteralPath "$ResultPath.tmp" -Encoding UTF8
 for ($attempt = 1; $attempt -le 20; $attempt++) {
  try {
   Move-Item -LiteralPath "$ResultPath.tmp" -Destination $ResultPath -Force
   break
  } catch {
   if ($attempt -eq 20) { throw }
   Start-Sleep -Milliseconds 100
  }
 }
 Add-Content -LiteralPath $LogPath -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $State $Message"
}
function Assert-Child([string]$Root, [string]$Target) {
 $rootPath = [IO.Path]::GetFullPath($Root).TrimEnd('\') + '\'
 $targetPath = [IO.Path]::GetFullPath($Target)
 if (!$targetPath.StartsWith($rootPath, [StringComparison]::OrdinalIgnoreCase)) { throw "Path outside expected directory: $targetPath" }
 if ((Test-Path -LiteralPath $targetPath) -and ((Get-Item -LiteralPath $targetPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw "Symbolic links and junctions are not supported: $targetPath" }
}
$AppDir = [IO.Path]::GetFullPath($AppDir)
$RestartExe = [IO.Path]::GetFullPath($RestartExe)
Assert-Child $AppDir $RestartExe
if ([IO.Path]::GetFileName($RestartExe) -ne 'MaskPOS.exe') { throw 'Restart executable must be MaskPOS.exe' }
$resultDir = [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($ResultPath))
New-Item -ItemType Directory -Path $resultDir -Force | Out-Null
New-Item -ItemType Directory -Path ([IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($LogPath))) -Force | Out-Null
$tempExtract = Join-Path ([IO.Path]::GetTempPath()) ('MaskPOS_Update_' + [guid]::NewGuid().ToString('N'))
$backupDir = $null
$changed = @()
$updatedProcess = $null
$registerClosed = $false
$protectedFiles = @('*.db', '*.db-*', '*.sqlite*', 'pos_config.json', 'cloudflare_pos_config.json', 'cloud_sync_device.json', 'config.json', 'maskpos.lock', 'cashier_recovery.json', 'pending_exchange_credit.json', '.restore_pending.json')
$protectedDirs = @('backups', 'data', 'receipts', 'reports', 'update_backups', '__pycache__')
try {
 Write-State 'starting' 'Checking the update package.'
 if ($ExpectedSha256 -notmatch '^[a-fA-F0-9]{64}$') { throw 'A valid SHA-256 digest is required' }
 if ((Get-FileHash -LiteralPath $PackageZip -Algorithm SHA256).Hash -ne $ExpectedSha256) { throw 'Update SHA-256 verification failed' }
 Write-State 'ready' 'Verified package; waiting for Mask POS to close.'
 $deadline = (Get-Date).AddSeconds(120)
 while ($ParentPid -gt 0 -and (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue)) {
  if ((Get-Date) -ge $deadline) { throw 'Mask POS did not close. No application files were replaced.' }
  Start-Sleep -Milliseconds 250
 }
 $registerClosed = $true
 if (Test-Path -LiteralPath (Join-Path $AppDir '.restore_pending.json')) { throw 'Complete the pending database restore before updating' }
 New-Item -ItemType Directory -Path $tempExtract | Out-Null
 Add-Type -AssemblyName System.IO.Compression.FileSystem
 $archive = [IO.Compression.ZipFile]::OpenRead($PackageZip)
 try {
  foreach ($entry in $archive.Entries) {
   Assert-Child $tempExtract (Join-Path $tempExtract $entry.FullName)
   if (($entry.ExternalAttributes -shr 16 -band 0xF000) -eq 0xA000) { throw 'Archive contains a symbolic link' }
  }
 } finally { $archive.Dispose() }
 Expand-Archive -LiteralPath $PackageZip -DestinationPath $tempExtract -Force
 $source = $tempExtract
 if (!(Test-Path -LiteralPath (Join-Path $source 'MaskPOS.exe'))) {
  $directories = @(Get-ChildItem -LiteralPath $tempExtract -Directory)
  if ($directories.Count -ne 1) { throw 'Cannot locate packaged application' }
  $source = $directories[0].FullName
 }
 if (!(Test-Path -LiteralPath (Join-Path $source 'MaskPOS.exe')) -or !(Test-Path -LiteralPath (Join-Path $source '_internal'))) { throw 'Update package is missing the application or runtime directory' }
 $backupRoot = Join-Path $AppDir 'update_backups'
 Assert-Child $AppDir $backupRoot
 $backupDir = Join-Path $backupRoot ('update_' + [guid]::NewGuid().ToString('N'))
 New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
 $names = @(Get-ChildItem -LiteralPath $source -Force | Where-Object {
  $item = $_
  $excluded = $protectedDirs -contains $item.Name
  foreach ($pattern in $protectedFiles) { if ($item.Name -like $pattern) { $excluded = $true } }
  !$excluded
 } | ForEach-Object { $_.Name })
 # Finish every backup before replacing anything.
 foreach ($name in $names) {
  $target = Join-Path $AppDir $name
  Assert-Child $AppDir $target
  if (Test-Path -LiteralPath $target) { Copy-Item -LiteralPath $target -Destination (Join-Path $backupDir $name) -Recurse -Force }
 }
 foreach ($name in $names) {
  $target = Join-Path $AppDir $name
  Assert-Child $AppDir $target
  $changed += $name
  if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Recurse -Force }
  Copy-Item -LiteralPath (Join-Path $source $name) -Destination $target -Recurse -Force
 }
 $ackPath = Join-Path $resultDir 'startup_ack.json'
 $nonce = [guid]::NewGuid().ToString('N')
 $env:MASKPOS_UPDATE_ACK_PATH = $ackPath
 $env:MASKPOS_UPDATE_NONCE = $nonce
 try { $updatedProcess = Start-Process -FilePath $RestartExe -WorkingDirectory $AppDir -WindowStyle Hidden -PassThru }
 finally {
  Remove-Item Env:MASKPOS_UPDATE_ACK_PATH -ErrorAction SilentlyContinue
  Remove-Item Env:MASKPOS_UPDATE_NONCE -ErrorAction SilentlyContinue
 }
 Write-State 'checking' 'Checking updated register startup.'
 $deadline = (Get-Date).AddSeconds(180)
 $healthy = $false
 while ((Get-Date) -lt $deadline) {
  $updatedProcess.Refresh()
  if ($updatedProcess.HasExited) { throw 'Updated application exited before confirming startup' }
  if (Test-Path -LiteralPath $ackPath) {
   try {
    $ack = Get-Content -LiteralPath $ackPath -Raw | ConvertFrom-Json
    if ($ack.nonce -eq $nonce -and $ack.pid -eq $updatedProcess.Id -and (!$ExpectedVersion -or $ack.version -eq $ExpectedVersion)) { $healthy = $true; break }
   } catch { }
  }
  Start-Sleep -Milliseconds 250
 }
 if (!$healthy) { throw 'Updated application did not confirm healthy startup' }
 Write-State 'success' 'Update installed and startup verified.'
} catch {
 $message = $_.Exception.Message
 if ($updatedProcess) {
  $updatedProcess.Refresh()
  if (!$updatedProcess.HasExited) { Stop-Process -Id $updatedProcess.Id -Force; $updatedProcess.WaitForExit() }
 }
 if ($changed.Count -and $backupDir) {
  try {
   foreach ($name in $changed) {
    $target = Join-Path $AppDir $name
    Assert-Child $AppDir $target
    if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Recurse -Force }
    $saved = Join-Path $backupDir $name
    if (Test-Path -LiteralPath $saved) { Copy-Item -LiteralPath $saved -Destination $target -Recurse -Force }
   }
   $message += ' Previous application files were restored.'
   Start-Process -FilePath $RestartExe -WorkingDirectory $AppDir -WindowStyle Hidden
  } catch { $message += " Rollback needs attention: $($_.Exception.Message). Backup: $backupDir" }
 } elseif ($registerClosed -and $ParentPid -gt 0) {
  try { Start-Process -FilePath $RestartExe -WorkingDirectory $AppDir -WindowStyle Hidden }
  catch { $message += " Could not reopen Mask POS: $($_.Exception.Message)" }
 }
 Write-State 'failed' $message
 if ($ShowFailureDialog -and $registerClosed) {
  Add-Type -AssemblyName System.Windows.Forms
  [void][System.Windows.Forms.MessageBox]::Show("$message`r`n`r`nInstaller log: $LogPath", 'Mask POS update', 'OK', 'Warning')
 }
 throw $message
} finally {
 if (Test-Path -LiteralPath $tempExtract) {
  Assert-Child ([IO.Path]::GetTempPath()) $tempExtract
  Remove-Item -LiteralPath $tempExtract -Recurse -Force
 }
}
