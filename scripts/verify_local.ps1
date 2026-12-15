param([string]$Python = '')
$ErrorActionPreference = 'Stop'
$project = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
Push-Location $project
try {
    if (!$Python) {
        $candidate = Join-Path $project 'venv\Scripts\python.exe'
        $Python = if (Test-Path -LiteralPath $candidate) { $candidate } else { 'python' }
    }
    & $Python -B -m unittest discover -s tests -v
    if ($LASTEXITCODE) { throw 'Python verification failed' }
    & node --test tests/cloud_reliability.mjs
    if ($LASTEXITCODE) { throw 'Cloud verification failed' }
    & node --check cloudflare-pos-api/src/index.js
    if ($LASTEXITCODE) { throw 'Cloud syntax verification failed' }
    foreach ($script in @('install_maskpos_update.ps1', 'make_update_zip.ps1')) {
        $parseTokens = $null
        $parseErrors = $null
        [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot $script), [ref]$parseTokens, [ref]$parseErrors) | Out-Null
        if ($parseErrors.Count) { throw ($parseErrors | Out-String) }
    }
    Write-Host 'Local verification passed. All test databases and installations were temporary.'
} finally { Pop-Location }
