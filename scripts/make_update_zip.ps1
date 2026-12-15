param(
    [Parameter(Mandatory = $true)]
    [string]$Version,

    [string]$DistPath = "dist\MaskPOS",
    [string]$OutputDir = "release"
)

$ErrorActionPreference = "Stop"

if (!(Test-Path $DistPath)) {
    throw "Build output not found: $DistPath"
}

New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
$zipPath = Join-Path $OutputDir "MaskPOS-v$Version.zip"
if (Test-Path $zipPath) {
    Remove-Item -LiteralPath $zipPath -Force
}

$temp = Join-Path ([System.IO.Path]::GetTempPath()) ("MaskPOS_release_" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $temp | Out-Null
$stage = Join-Path $temp "MaskPOS"
Copy-Item -LiteralPath $DistPath -Destination $stage -Recurse -Force

$protectedFiles = @(
    "pos.db",
    "pos copy.db",
    "pos_backup_pre_overwrite.db",
    "pos_config.json",
    "cloudflare_pos_config.json",
    "cloud_sync_device.json",
    "config.json",
    "maskpos.lock",
    "cashier_recovery.json"
    "pending_exchange_credit.json"
    ".restore_pending.json"
)
$protectedDirs = @("backups", "data", "receipts", "reports", "__pycache__", "update_backups")

$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\') + '\'
$resolvedTemp = [IO.Path]::GetFullPath($temp)
if (!$resolvedTemp.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase)) { throw 'Release staging path is outside the temporary directory' }
$stageRoot = [IO.Path]::GetFullPath($stage).TrimEnd('\') + '\'

foreach ($name in $protectedFiles) {
    $path = Join-Path $stage $name
    if (Test-Path $path) {
        Remove-Item -LiteralPath $path -Force
    }
}
foreach ($name in $protectedDirs) {
    $path = Join-Path $stage $name
    if (Test-Path $path) {
        Remove-Item -LiteralPath $path -Recurse -Force
    }
}

# Exclude every database and SQLite sidecar, including unexpectedly named copies.
Get-ChildItem -LiteralPath $stage -Recurse -File -Force | Where-Object {
    $_.Name -match '(?i)\.(db|sqlite|sqlite3)(-(wal|shm|journal))?$'
} | ForEach-Object {
    if (!$_.FullName.StartsWith($stageRoot, [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe release staging path' }
    Remove-Item -LiteralPath $_.FullName -Force
}

Compress-Archive -Path $stage -DestinationPath $zipPath -Force
$digest = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
Set-Content -LiteralPath "$zipPath.sha256" -Value "$digest  $([IO.Path]::GetFileName($zipPath))" -Encoding ASCII
Remove-Item -LiteralPath $temp -Recurse -Force

Write-Host "Created $zipPath"
