param(
    [Parameter(Mandatory=$true)][string]$InstallerScript,
    [string]$AppExe
)

$ErrorActionPreference = 'Stop'
function Get-RunningRegisters {
    @(Get-Process -Name MaskPOS -ErrorAction SilentlyContinue)
}

if (!$AppExe) {
    $running = @(Get-RunningRegisters)
    if ($running.Count -eq 1 -and $running[0].Path) {
        $AppExe = $running[0].Path
    } else {
        Add-Type -AssemblyName System.Windows.Forms
        $picker = New-Object System.Windows.Forms.OpenFileDialog
        $picker.Title = 'Choose the MaskPOS.exe you normally open'
        $picker.Filter = 'Mask POS application (MaskPOS.exe)|MaskPOS.exe'
        try {
            if ($picker.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
                throw 'No Mask POS installation was selected.'
            }
            $AppExe = $picker.FileName
        } finally {
            $picker.Dispose()
        }
    }
}

$AppExe = (Get-Item -LiteralPath $AppExe).FullName
$appDir = [IO.Path]::GetDirectoryName($AppExe)
if ([IO.Path]::GetFileName($AppExe) -ne 'MaskPOS.exe' -or
    !(Test-Path -LiteralPath (Join-Path $appDir '_internal') -PathType Container)) {
    throw 'Choose MaskPOS.exe in the installed Mask POS folder.'
}

$repo = 'dani01kh/mask-pos'
$headers = @{ 'User-Agent' = 'MaskPOS-Update-Recovery'; 'Accept' = 'application/vnd.github+json' }
$release = Invoke-RestMethod -Uri "https://api.github.com/repos/$repo/releases/latest" -Headers $headers -TimeoutSec 30
$tag = [string]$release.tag_name
if ($tag -notmatch '^v\d+\.\d+(\.\d+)?$') { throw 'GitHub returned an unrecognized Mask POS version.' }
$filename = "MaskPOS-$tag.zip"
$asset = @($release.assets | Where-Object { $_.name -ceq $filename })
if ($asset.Count -ne 1 -or [string]($asset[0].digest) -notmatch '^sha256:([a-fA-F0-9]{64})$') {
    throw 'The latest Mask POS release is missing its verified update package.'
}
$digest = $Matches[1].ToLowerInvariant()
$updateRoot = Join-Path $env:LOCALAPPDATA 'MaskPOS\updates'
$downloads = Join-Path $updateRoot 'downloads'
$job = Join-Path $updateRoot ('recovery_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $downloads,$job -Force | Out-Null
$zip = Join-Path $downloads $filename
$reuse = (Test-Path -LiteralPath $zip -PathType Leaf) -and
    ((Get-Item -LiteralPath $zip).Length -eq [long]$asset[0].size) -and
    ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -eq $digest)
if (!$reuse) {
    Write-Host "Downloading Mask POS $tag from GitHub..."
    $download = Join-Path $job $filename
    $url = "https://github.com/$repo/releases/download/$tag/$filename"
    Invoke-WebRequest -Uri $url -UseBasicParsing -Headers $headers -OutFile $download -TimeoutSec 1800
    if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -ne $digest) {
        throw 'The downloaded ZIP failed its SHA-256 check.'
    }
    $zip = $download
} else {
    Write-Host "Using the verified Mask POS $tag download already on this computer."
}

Write-Host "Installation: $AppExe"
$sameRegisterRunning = { @(Get-RunningRegisters | Where-Object { !$_.Path -or $_.Path -eq $AppExe }).Count -gt 0 }
if (& $sameRegisterRunning) {
    Read-Host 'Close Mask POS normally, then press Enter here' | Out-Null
    if (& $sameRegisterRunning) { throw 'Mask POS is still open. Close it and run this recovery again.' }
}

Write-Host 'Installing Mask POS...'
$log = Join-Path $job 'install.log'
try {
    & ([scriptblock]::Create($InstallerScript)) -PackageZip $zip -AppDir $appDir -RestartExe $AppExe -ParentPid 0 `
        -LogPath $log -ResultPath (Join-Path $job 'result.json') -ExpectedVersion ($tag.Substring(1)) `
        -ExpectedSha256 $digest -NonInteractive
    Write-Host "Mask POS $tag is installed and has reopened."
} catch {
    throw "$($_.Exception.Message) Log: $log"
}
