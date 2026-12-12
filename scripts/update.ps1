# Windows PowerShell 5.1+; manual, offline, backed-up fast-forward update.
param(
    [switch]$ApplicationStopped,
    [string]$ConfirmUpdate
)

$ErrorActionPreference = 'Stop'

function Invoke-UpdateCommand {
    param([string]$Command, [string[]]$Arguments)
    $global:LASTEXITCODE = 0
    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed (exit $LASTEXITCODE): $Command $($Arguments -join ' ')"
    }
}

function Assert-ApplicationStopped {
    param([string]$ProjectRoot)
    $venvPrefix = (Join-Path $ProjectRoot '.venv') + '\'
    $processes = Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" -ErrorAction Stop
    foreach ($process in $processes) {
        if (($process.ExecutablePath -and $process.ExecutablePath.StartsWith($venvPrefix, [StringComparison]::OrdinalIgnoreCase)) -or
            ($process.CommandLine -and $process.CommandLine.IndexOf($ProjectRoot, [StringComparison]::OrdinalIgnoreCase) -ge 0)) {
            throw "Project Python process $($process.ProcessId) is still running. Stop all application/importer clients first."
        }
    }
}

$previousCommit = $null
$updatedCommit = $null
$backupSet = $null
$locationPushed = $false
$exitCode = 1
try {
    $projectRoot = Split-Path -Parent $PSScriptRoot
    if (-not $ApplicationStopped) {
        throw 'Stop the application and all importer/database clients, then pass -ApplicationStopped to confirm they will remain stopped.'
    }
    Assert-ApplicationStopped -ProjectRoot $projectRoot
    if (-not $ConfirmUpdate) {
        $ConfirmUpdate = Read-Host 'Keep all clients stopped. Type UPDATE to back up and update this installation'
    }
    if ($ConfirmUpdate -cne 'UPDATE') { throw 'Update cancelled: explicit confirmation UPDATE is required.' }
    $git = Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue
    if (-not $git) { throw 'Git for Windows is required on PATH.' }
    $python = Join-Path $projectRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'Existing virtual environment is missing/incomplete. Repair it with scripts/setup.ps1 before updating.'
    }
    Push-Location -LiteralPath $projectRoot
    $locationPushed = $true
    $dirty = @(Invoke-UpdateCommand $git.Source @('status', '--porcelain', '--untracked-files=no'))
    if ($dirty.Count) { throw 'Uncommitted tracked changes found. Commit or resolve them manually before updating.' }
    $previousCommit = (Invoke-UpdateCommand $git.Source @('rev-parse', 'HEAD')).Trim()
    Write-Host "Previous commit: $previousCommit"
    # Fail before backing up if there is no configured tracking branch.
    $upstream = (Invoke-UpdateCommand $git.Source @('rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{upstream}')).Trim()

    $backupSet = (Invoke-UpdateCommand $python @('-B', '-m', 'app.backup', 'backup') | Out-String).Trim()
    if (-not $backupSet -or -not (Test-Path -LiteralPath $backupSet -PathType Container)) {
        throw 'Backup command did not return a backup-set directory. No update was attempted.'
    }
    $manifest = (Invoke-UpdateCommand $python @('-B', '-m', 'app.backup', 'verify', $backupSet) | Out-String) | ConvertFrom-Json
    if ($manifest.format_version -ne 1 -or -not $manifest.files.database -or
        -not $manifest.files.corrections -or -not $manifest.files.visibility) {
        throw 'Backup verification returned an unexpected manifest. No update was attempted.'
    }
    Write-Host "Verified backup: $backupSet"
    Assert-ApplicationStopped -ProjectRoot $projectRoot
    Invoke-UpdateCommand $git.Source @('fetch') | Out-Host
    $targetCommit = (Invoke-UpdateCommand $git.Source @('rev-parse', $upstream)).Trim()
    Invoke-UpdateCommand $git.Source @('merge-base', '--is-ancestor', $previousCommit, $targetCommit) | Out-Host
    $dirty = @(Invoke-UpdateCommand $git.Source @('status', '--porcelain', '--untracked-files=no'))
    if ($dirty.Count) { throw 'Tracked files changed during backup/fetch. Update stopped.' }
    $tracked = @(Invoke-UpdateCommand $git.Source @('-c', 'core.quotepath=false', 'ls-files'))
    $changed = @(Invoke-UpdateCommand $git.Source @('-c', 'core.quotepath=false', 'diff', '--name-only', '--no-renames', $previousCommit, $targetCommit, '--'))
    $protectedPaths = @($manifest.files.database.original_path, $manifest.files.corrections.original_path,
                         $manifest.files.visibility.original_path)
    $source = $env:VIRTUALDJ_XML_PATH
    if (-not $source) { $source = 'database.xml' }
    $database = $env:KARAOKE_DB_PATH
    if (-not $database) { $database = 'karaoke.db' }
    foreach ($configuredPath in @($source, $database)) {
        if ($configuredPath -eq '~' -or $configuredPath.StartsWith('~\') -or $configuredPath.StartsWith('~/')) {
            $configuredPath = Join-Path ([Environment]::GetFolderPath('UserProfile')) $configuredPath.Substring(1).TrimStart('\', '/')
        }
        if (-not [IO.Path]::IsPathRooted($configuredPath)) { $configuredPath = Join-Path $projectRoot $configuredPath }
        $protectedPaths += [IO.Path]::GetFullPath($configuredPath)
    }
    foreach ($name in $changed) {
        $fullPath = [IO.Path]::GetFullPath((Join-Path $projectRoot $name))
        if (-not $fullPath.StartsWith($projectRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Incoming path lies outside the project. Update stopped.'
        }
        if ($name -match '^(manual_corrections[^/\\]*|catalog_visibility\.json|karaoke\.db(?:-.*)?|database\.xml|\.env(?:\..*)?|\.catalog-writer\.lock)$' -or
            $protectedPaths -contains $fullPath -or
            $protectedPaths -contains ($fullPath -replace '-(?:wal|shm|journal)$', '') -or
            ((Test-Path -LiteralPath $fullPath) -and $tracked -notcontains $name)) {
            throw "Incoming change would affect protected/local data: $name. Update stopped; review it manually."
        }
    }
    Assert-ApplicationStopped -ProjectRoot $projectRoot
    # Pin the inspected fetch result. Pulling from the local object avoids a
    # second network fetch racing the protected-path inspection above.
    Invoke-UpdateCommand $git.Source @('pull', '--ff-only', '.', $targetCommit) | Out-Host
    $updatedCommit = (Invoke-UpdateCommand $git.Source @('rev-parse', 'HEAD')).Trim()
    Write-Host "Updated commit: $updatedCommit"
    if ($updatedCommit -ne $targetCommit) { throw 'Updated commit differs from the inspected target. Keep the application stopped.' }
    Invoke-UpdateCommand $python @('-B', '-m', 'pip', 'install', '-r', (Join-Path $projectRoot 'requirements.txt')) | Out-Host
    Write-Host 'Update complete. No server was restarted. Review README and run startup/readiness checks manually.'
    $exitCode = 0
} catch {
    [Console]::Error.WriteLine("Update failed: $($_.Exception.Message)")
    [Console]::Error.WriteLine("Keep every client stopped. Previous commit: $previousCommit; updated commit: $updatedCommit")
    if ($backupSet) { [Console]::Error.WriteLine("Backup set (verify before recovery): $backupSet") }
    [Console]::Error.WriteLine('Inspect git status. Do not retry blindly or discard local changes. Recover the previous code in a separate checkout if needed and reinstall its dependencies.')
    [Console]::Error.WriteLine('If data recovery is needed, use the known-good backup CLI: python -m app.backup verify "<backup-set>" then python -m app.backup restore "<backup-set>" --offline --confirm RESTORE.')
    [Console]::Error.WriteLine('Set the intended KARAOKE_DB_PATH; JSON restores into the chosen project root. Retain the restore safety backup. No automatic rollback or restart was attempted.')
} finally {
    if ($locationPushed) { Pop-Location }
}
exit $exitCode
