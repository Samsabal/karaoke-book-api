# Windows PowerShell 5.1+; foreground production startup, no data initialization.
param([ValidateRange(1, 65535)][int]$Port = 8000)

$ErrorActionPreference = 'Stop'

function Invoke-StartupPython {
    param([string]$Command, [string[]]$Arguments)
    $global:LASTEXITCODE = 0
    & $Command @Arguments | Out-Host
    return $LASTEXITCODE
}

$previousUsername = $env:ADMIN_USERNAME
$previousPassword = $env:ADMIN_PASSWORD
$previousEnvironment = $env:KARAOKE_ENV
$securePassword = $null
$locationPushed = $false
$exitCode = 1

try {
    $projectRoot = Split-Path -Parent $PSScriptRoot
    $python = Join-Path $projectRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'Virtual environment missing or incomplete. Run scripts/setup.ps1; no environment will be created by startup.'
    }
    Push-Location -LiteralPath $projectRoot
    $locationPushed = $true
    # Never allow this launcher to enable development schema initialization.
    $env:KARAOKE_ENV = 'production'
    if (-not $env:ADMIN_USERNAME) {
        $env:ADMIN_USERNAME = Read-Host 'Administrator username'
    }
    if (-not $env:ADMIN_USERNAME -or $env:ADMIN_USERNAME.Contains(':')) {
        throw 'Administrator username must be nonempty and contain no colon.'
    }
    if (-not $env:ADMIN_PASSWORD) {
        $securePassword = Read-Host 'Administrator password' -AsSecureString
        $credential = New-Object System.Management.Automation.PSCredential($env:ADMIN_USERNAME, $securePassword)
        $env:ADMIN_PASSWORD = $credential.GetNetworkCredential().Password
        $credential = $null
    }
    if (-not $env:ADMIN_PASSWORD) { throw 'Administrator password must be nonempty.' }

    # Reuse the read-only application checks and its exact configured path rules.
    # XML failure is diagnostic only: the existing public catalog remains usable.
    $preflight = @'
import sys
from app.services.readiness import readiness_report
report = readiness_report()
for name, check in report['checks'].items():
    if not check['ok']:
        print(name + ': ' + check['detail'])
sys.exit(0 if report['ready'] else 1)
'@
    $checkExit = Invoke-StartupPython -Command $python -Arguments @('-c', $preflight)
    if ($checkExit -in @(130, -1073741510)) {
        throw (New-Object System.OperationCanceledException)
    }
    if ($checkExit -ne 0) {
        throw 'Startup checks failed. Check the diagnostics above; restore a verified backup for missing data/configuration. Nothing was initialized.'
    }
    Write-Host "Starting http://127.0.0.1:$Port (production, one worker). Press Ctrl+C to stop."
    $serverExit = Invoke-StartupPython -Command $python -Arguments @(
        '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', "$Port",
        '--workers', '1', '--lifespan', 'on'
    )
    if ($serverExit -in @(0, 130, -1073741510)) {
        Write-Host 'Application stopped.'
        $exitCode = 0
    } else {
        throw "Uvicorn exited with code $serverExit. Check for an occupied port, missing dependencies or startup errors."
    }
} catch [System.Management.Automation.PipelineStoppedException], [System.OperationCanceledException] {
    [Console]::WriteLine('Application stopped.')
    $exitCode = 0
} catch {
    [Console]::Error.WriteLine("Startup failed: $($_.Exception.Message)")
} finally {
    # Prompted secrets exist only in process memory/environment while needed.
    [Environment]::SetEnvironmentVariable('ADMIN_USERNAME', $previousUsername, 'Process')
    [Environment]::SetEnvironmentVariable('ADMIN_PASSWORD', $previousPassword, 'Process')
    [Environment]::SetEnvironmentVariable('KARAOKE_ENV', $previousEnvironment, 'Process')
    if ($null -ne $securePassword) { $securePassword.Dispose() }
    if ($locationPushed) { Pop-Location }
}
exit $exitCode
