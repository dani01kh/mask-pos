param(
    [Parameter(Mandatory=$true)][string]$InstallerScript,
    [string]$AppExe
)

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

function Test-VerifiedPackage([string]$Path, [long]$Size, [string]$Digest) {
    (Test-Path -LiteralPath $Path -PathType Leaf) -and
        ((Get-Item -LiteralPath $Path).Length -eq $Size) -and
        ((Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash -eq $Digest)
}

function Get-VerifiedPackage([string]$Url, [string]$Zip, [long]$Size, [string]$Digest) {
    if ($Size -le 0) { throw 'GitHub did not report a valid package size.' }
    if (Test-VerifiedPackage $Zip $Size $Digest) {
        Write-Host 'Using the verified update already on this computer.'
        return
    }
    $partial = "$Zip.part"
    $buffer = New-Object byte[] (256 * 1024)
    for ($attempt = 1; $attempt -le 6; $attempt++) {
        if (Test-VerifiedPackage $partial $Size $Digest) {
            Move-Item -LiteralPath $partial -Destination $Zip -Force
            return
        }
        $offset = 0L
        if (Test-Path -LiteralPath $partial) {
            $offset = (Get-Item -LiteralPath $partial).Length
            if ($offset -ge $Size) {
                Remove-Item -LiteralPath $partial -Force
                $offset = 0L
            }
        }
        $response = $null
        $stream = $null
        $file = $null
        try {
            $request = [Net.HttpWebRequest]::Create($Url)
            $request.UserAgent = 'MaskPOS-Update-Recovery'
            $request.AllowAutoRedirect = $true
            $request.Timeout = 30000
            $request.ReadWriteTimeout = 90000
            $request.Headers['Accept-Encoding'] = 'identity'
            if ($offset -gt 0) { $request.AddRange($offset) }
            $response = $request.GetResponse()
            if ([int]$response.StatusCode -eq 206) {
                if ($response.Headers['Content-Range'] -notmatch '^bytes (\d+)-(\d+)/(\d+)$' -or
                    [long]$Matches[1] -ne $offset -or [long]$Matches[2] -lt $offset -or
                    [long]$Matches[2] -ge $Size -or [long]$Matches[3] -ne $Size) {
                    Remove-Item -LiteralPath $partial -Force -ErrorAction SilentlyContinue
                    throw 'GitHub returned an unexpected download range.'
                }
                $mode = [IO.FileMode]::Append
            } elseif ([int]$response.StatusCode -eq 200) {
                $offset = 0L
                $mode = [IO.FileMode]::Create
                if ($response.ContentLength -ge 0 -and $response.ContentLength -ne $Size) {
                    throw 'GitHub returned a different package size.'
                }
            } else { throw "Unexpected HTTP response: $($response.StatusCode)" }
            $stream = $response.GetResponseStream()
            $file = [IO.File]::Open($partial, $mode, [IO.FileAccess]::Write, [IO.FileShare]::None)
            $done = $offset
            $lastPercent = -10
            while (($count = $stream.Read($buffer, 0, $buffer.Length)) -gt 0) {
                $file.Write($buffer, 0, $count)
                $done += $count
                if ($done -gt $Size) { throw 'Download exceeded the expected ZIP size.' }
                $percent = [int][Math]::Floor(100.0 * $done / $Size)
                if ($percent -ge $lastPercent + 10 -or $percent -eq 100) {
                    Write-Host "Downloading update: $percent%"
                    $lastPercent = $percent
                }
            }
            if ($done -ne $Size) { throw 'The connection closed before the ZIP finished downloading.' }
        } catch {
            $lastError = $_.Exception.Message
            if ($_.Exception.InnerException -is [Net.WebException]) {
                $webError = $_.Exception.InnerException
                if ($webError.Response) {
                    if ([int]$webError.Response.StatusCode -eq 416) {
                        Remove-Item -LiteralPath $partial -Force -ErrorAction SilentlyContinue
                    }
                    $webError.Response.Dispose()
                }
            }
            Write-Host "Download attempt $attempt interrupted: $lastError"
        } finally {
            if ($file) { $file.Dispose() }
            if ($stream) { $stream.Dispose() }
            if ($response) { $response.Dispose() }
        }
        if (Test-VerifiedPackage $partial $Size $Digest) {
            Move-Item -LiteralPath $partial -Destination $Zip -Force
            return
        }
        if ((Test-Path -LiteralPath $partial) -and (Get-Item -LiteralPath $partial).Length -ge $Size) {
            Remove-Item -LiteralPath $partial -Force
            $lastError = 'The downloaded ZIP failed its SHA-256 check.'
        }
        if ($attempt -lt 6) { Start-Sleep -Seconds ([Math]::Min([Math]::Pow(2, $attempt - 1), 10)) }
    }
    throw "Download interrupted. Run this recovery again to resume. Last error: $lastError"
}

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
for ($attempt = 1; $attempt -le 3; $attempt++) {
    try {
        $release = Invoke-RestMethod -Uri "https://api.github.com/repos/$repo/releases/latest" -Headers $headers -TimeoutSec 30
        break
    } catch {
        if ($attempt -eq 3) { throw }
        Start-Sleep -Seconds $attempt
    }
}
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
Write-Host "Downloading Mask POS $tag from GitHub..."
$url = "https://github.com/$repo/releases/download/$tag/$filename"
Get-VerifiedPackage $url $zip ([long]$asset[0].size) $digest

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
