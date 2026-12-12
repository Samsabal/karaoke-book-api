# Windows PowerShell 5.1+; installs software dependencies, never application data.
$ErrorActionPreference = 'Stop'

function Invoke-SetupCommand {
    param([string]$Command, [string[]]$Arguments)
    $global:LASTEXITCODE = 0
    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed (exit $LASTEXITCODE): $Command $($Arguments -join ' ')"
    }
}

function Test-SetupPython {
    param([string]$Command, [string[]]$Prefix = @())
    $version = Invoke-SetupCommand -Command $Command -Arguments ($Prefix + @(
        '-c', 'import sys; print("{}.{}".format(*sys.version_info[:2]))'
    ))
    if ([version]($version.Trim()) -lt [version]'3.11') {
        throw "Python 3.11+ is required; found $version at $Command"
    }
}

function Invoke-ProjectSetup {
    param([string]$ProjectRoot)
    $requirements = Join-Path $ProjectRoot 'requirements.txt'
    if (-not (Test-Path -LiteralPath $requirements -PathType Leaf)) {
        throw "Missing requirements.txt at $requirements"
    }
    $git = Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue
    if (-not $git) { throw 'Git is required. Install Git for Windows and reopen PowerShell.' }
    Invoke-SetupCommand -Command $git.Source -Arguments @('--version') | Out-Host

    $python = $null
    $prefix = @()
    foreach ($candidate in @('py.exe', 'python.exe', 'python3.exe')) {
        $found = Get-Command $candidate -CommandType Application -ErrorAction SilentlyContinue
        if (-not $found) { continue }
        $candidatePrefix = @()
        if ($candidate -eq 'py.exe') { $candidatePrefix = @('-3') }
        try {
            Test-SetupPython -Command $found.Source -Prefix $candidatePrefix
            $python = $found.Source
            $prefix = $candidatePrefix
            break
        } catch { Write-Host "Skipping ${candidate}: $($_.Exception.Message)" }
    }
    if (-not $python) { throw 'Working Python 3.11+ is required. Install it with the Python launcher/PATH enabled and reopen PowerShell.' }

    $venv = Join-Path $ProjectRoot '.venv'
    if (-not (Test-Path -LiteralPath $venv)) {
        Write-Host "Creating virtual environment: $venv"
        Invoke-SetupCommand -Command $python -Arguments ($prefix + @('-m', 'venv', $venv)) | Out-Host
    }
    $venvPython = Join-Path $venv 'Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
        throw 'Existing .venv is incomplete. Repair it manually; setup will not delete or replace it.'
    }
    Test-SetupPython -Command $venvPython
    Write-Host 'Installing dependencies from requirements.txt...'
    Invoke-SetupCommand -Command $venvPython -Arguments @('-m', 'pip', 'install', '-r', $requirements) | Out-Host

    $database = $env:KARAOKE_DB_PATH
    if (-not $database) { $database = 'karaoke.db' }
    # Match the application's project-relative path resolution, including ~.
    if ($database -eq '~' -or $database.StartsWith('~\') -or $database.StartsWith('~/')) {
        $database = Join-Path ([Environment]::GetFolderPath('UserProfile')) $database.Substring(1).TrimStart('\', '/')
    }
    if (-not [IO.Path]::IsPathRooted($database)) { $database = Join-Path $ProjectRoot $database }
    $database = [IO.Path]::GetFullPath($database)
    foreach ($path in @($database, (Join-Path $ProjectRoot 'manual_corrections.json'), (Join-Path $ProjectRoot 'catalog_visibility.json'))) {
        $status = 'MISSING'
        if (Test-Path -LiteralPath $path -PathType Leaf) { $status = 'PRESENT (unchanged; integrity not checked)' }
        Write-Host "${status}: $path"
    }
    Write-Host 'No database or JSON configuration was created, reset or deleted.'
    Write-Host 'For migration, stop all application/database clients and restore a verified backup.'
    Write-Host 'Set KARAOKE_DB_PATH first if using a custom destination; JSON restores into this project root.'
    Write-Host "From '$ProjectRoot', run:"
    Write-Host '.\.venv\Scripts\python.exe -m app.backup verify "<backup-set>"'
    Write-Host '.\.venv\Scripts\python.exe -m app.backup restore "<backup-set>" --offline --confirm RESTORE'
    Write-Host 'Keep the reported safety backup. Do not initialize empty settings when migrating existing data.'
    Write-Host 'Setup complete. Configure credentials/XML and follow README startup/readiness instructions; no server was started.'
}

try {
    $projectRoot = Split-Path -Parent $PSScriptRoot
    Invoke-ProjectSetup -ProjectRoot $projectRoot
    exit 0
} catch {
    [Console]::Error.WriteLine("Setup failed: $($_.Exception.Message)")
    exit 1
}
