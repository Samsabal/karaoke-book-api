"""Offline updater control flow, with Git/backup/install commands mocked."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'update.ps1'
POWERSHELL = shutil.which('powershell.exe')
pytestmark = pytest.mark.skipif(not POWERSHELL, reason='Windows PowerShell required')

MOCKS = r'''
function Read-Host {
    param($Prompt)
    Add-Content -LiteralPath $env:UPDATE_LOG -Value 'confirmation prompted'
    return $env:UPDATE_ANSWER
}
function Get-Command {
    param($Name, $CommandType, $ErrorAction)
    if ($env:UPDATE_CASE -eq 'missing_git') { return }
    [pscustomobject]@{Source='git.exe'}
}
function Get-CimInstance {
    param($ClassName, $Filter, $ErrorAction)
    $script:checks++
    if ($env:UPDATE_CASE -eq 'cim_failure') { throw 'Process inventory unavailable' }
    if ($env:UPDATE_CASE -eq 'commandline_running') {
        [pscustomobject]@{ExecutablePath='C:\Python\python.exe'; CommandLine=('python ' + $env:UPDATE_ROOT + '\import_virtualdj.py'); ProcessId=123}
    }
    if ($env:UPDATE_CASE -eq 'running' -or ($env:UPDATE_CASE -eq 'late_running' -and $script:checks -gt 1)) {
        [pscustomobject]@{ExecutablePath=(Join-Path $env:UPDATE_ROOT '.venv\Scripts\python.exe'); CommandLine='uvicorn app.main:app'; ProcessId=123}
    }
}
function Invoke-UpdateCommand {
    param([string]$Command, [string[]]$Arguments)
    Add-Content -LiteralPath $env:UPDATE_LOG -Value (@{command=$Command; arguments=$Arguments; cwd=(Get-Location).Path;
        database=$env:KARAOKE_DB_PATH; xml=$env:VIRTUALDJ_XML_PATH} | ConvertTo-Json -Compress)
    $case = $env:UPDATE_CASE
    if ($Command -eq 'git.exe') {
        switch ($Arguments[0]) {
            'status' {
                $script:statuses++
                if ($case -eq 'dirty' -or ($case -eq 'late_dirty' -and $script:statuses -gt 1)) { ' M README.md' }
                return
            }
            'rev-parse' {
                if ($Arguments -contains '--abbrev-ref') {
                    if ($case -eq 'no_upstream') { throw 'No upstream configured' }
                    'origin/main'; return
                }
                if ($Arguments[1] -eq 'HEAD' -and -not $script:pulled) { 'aaaaaaaa'; return }
                'bbbbbbbb'; return
            }
            'fetch' { if ($case -eq 'fetch_failure') { throw 'Fetch failed' }; return }
            'merge-base' { if ($case -eq 'diverged') { throw 'Not a fast forward' }; return }
            'pull' { if ($case -eq 'pull_failure') { throw 'Pull failed' }; $script:pulled=$true; return }
            '-c' {
                if ($Arguments -contains 'ls-files') { 'README.md'; 'app/main.py'; return }
                switch ($case) {
                    'incoming_json' { 'catalog_visibility.json'; return }
                    'incoming_corrections' { 'manual_corrections.json'; return }
                    'incoming_database' { 'data/custom.db'; return }
                    'incoming_xml' { 'sources/custom.xml'; return }
                    'incoming_env' { '.env'; return }
                    'local_collision' { 'local.txt'; return }
                }
                'app/main.py'; return
            }
        }
        throw 'Unexpected Git command'
    }
    if ($Arguments -contains 'app.backup') {
        if ($Arguments -contains 'backup') {
            if ($case -eq 'backup_failure') { throw 'Backup failed' }
            $backup = Join-Path $env:UPDATE_ROOT 'backups\test-set'
            New-Item -ItemType Directory -Path $backup -Force | Out-Null
            $backup; return
        }
        if ($case -eq 'verify_failure') { throw 'Backup checksum mismatch' }
        $files = @{}
        foreach ($role in @('database','corrections','visibility')) {
            $name = @{database='data\custom.db'; corrections='manual_corrections.json'; visibility='catalog_visibility.json'}[$role]
            $files[$role] = @{original_path=(Join-Path $env:UPDATE_ROOT $name); present=$true}
        }
        @{format_version=1; files=$files} | ConvertTo-Json -Depth 4 -Compress
        return
    }
    if ($Arguments -contains 'pip') {
        if ($case -eq 'install_failure') { throw 'Dependency installation failed' }
        return
    }
    throw 'Unexpected Python command'
}
'''


@pytest.fixture
def project(tmp_path):
    root = tmp_path / 'project with spaces'
    scripts = root / 'scripts'
    scripts.mkdir(parents=True)
    python = root / '.venv' / 'Scripts' / 'python.exe'
    python.parent.mkdir(parents=True)
    python.write_text('mock interpreter')
    text = SCRIPT.read_text()
    start = text.index('function Invoke-UpdateCommand')
    end = text.index('function Assert-ApplicationStopped')
    text = text[:start] + MOCKS + text[end:]
    (scripts / 'update.ps1').write_text(text)
    protected = []
    for name in ('data/custom.db', 'manual_corrections.json', 'catalog_visibility.json', '.env', 'sources/custom.xml', 'local.txt'):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'preserve this local data')
        protected.append(path)
    log = tmp_path / 'commands.log'
    elsewhere = tmp_path / 'other working directory'
    elsewhere.mkdir()
    def run(case='success', stopped=True, confirmation='UPDATE', answer='UPDATE'):
        env = os.environ.copy()
        env.update(UPDATE_CASE=case, UPDATE_ROOT=str(root), UPDATE_LOG=str(log), UPDATE_ANSWER=answer,
                   KARAOKE_DB_PATH='data/custom.db', VIRTUALDJ_XML_PATH='sources/custom.xml')
        args = [POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', str(scripts / 'update.ps1')]
        if stopped:
            args += ['-ApplicationStopped']
        if confirmation is not None:
            args += ['-ConfirmUpdate', confirmation]
        before = [path.read_bytes() for path in protected]
        result = subprocess.run(args, cwd=elsewhere, env=env, capture_output=True, text=True, timeout=30)
        assert [path.read_bytes() for path in protected] == before
        lines = log.read_text().splitlines() if log.exists() else []
        return result, [json.loads(line) for line in lines if line.startswith('{')], lines
    return root, run


def test_backup_verified_before_fetch_and_pinned_ff_pull_then_install(project):
    root, run = project
    result, calls, _ = run()
    assert result.returncode == 0, result.stderr
    args = [call['arguments'] for call in calls]
    backup = next(i for i, a in enumerate(args) if 'backup' in a)
    verify = next(i for i, a in enumerate(args) if 'verify' in a)
    fetch = args.index(['fetch'])
    pull = args.index(['pull', '--ff-only', '.', 'bbbbbbbb'])
    install = next(i for i, a in enumerate(args) if 'pip' in a)
    assert backup < verify < fetch < pull < install
    assert all(call['cwd'] == str(root) for call in calls)
    assert all(call['database'] == 'data/custom.db' and call['xml'] == 'sources/custom.xml' for call in calls)
    assert args[install] == ['-B', '-m', 'pip', 'install', '-r', str(root / 'requirements.txt')]
    assert 'Previous commit: aaaaaaaa' in result.stdout and 'Updated commit: bbbbbbbb' in result.stdout
    assert not any(word in a for a in args for word in ('reset', 'clean', 'checkout', 'uvicorn', 'restore'))


@pytest.mark.parametrize('case,forbidden', [
    ('dirty','backup'), ('no_upstream','backup'), ('backup_failure','fetch'), ('verify_failure','fetch'),
    ('fetch_failure','pull'), ('diverged','pull'), ('pull_failure','pip'), ('late_dirty','pull'),
    ('late_running','fetch'), ('incoming_json','pull'), ('incoming_corrections','pull'),
    ('incoming_database','pull'), ('incoming_xml','pull'), ('incoming_env','pull'), ('local_collision','pull'),
])
def test_failures_stop_without_running_later_steps(project, case, forbidden):
    _, run = project
    result, calls, _ = run(case)
    assert result.returncode == 1 and 'Update failed:' in result.stderr
    assert 'Keep every client stopped' in result.stderr and 'No automatic rollback or restart' in result.stderr
    assert not any(forbidden in call['arguments'] for call in calls)


def test_dependency_failure_reports_both_commits_and_backup(project):
    _, run = project
    result, _, _ = run('install_failure')
    assert result.returncode == 1
    assert 'aaaaaaaa' in result.stderr and 'bbbbbbbb' in result.stderr and 'test-set' in result.stderr
    assert 'app.backup restore' in result.stderr and '--offline --confirm RESTORE' in result.stderr


@pytest.mark.parametrize('case', ['running', 'commandline_running', 'cim_failure', 'missing_git'])
def test_preconditions_prevent_any_external_changes(project, case):
    _, run = project
    result, calls, _ = run(case)
    assert result.returncode == 1 and not calls


def test_stopped_attestation_and_explicit_confirmation_are_required(project):
    _, run = project
    result, calls, _ = run(stopped=False)
    assert result.returncode == 1 and '-ApplicationStopped' in result.stderr and not calls
    result, calls, _ = run(confirmation='no')
    assert result.returncode == 1 and 'explicit confirmation' in result.stderr and not calls


def test_prompted_confirmation_accepts_only_update(project):
    _, run = project
    result, _, lines = run(confirmation=None)
    assert result.returncode == 0, result.stderr
    assert 'confirmation prompted' in lines


def test_missing_virtual_environment_is_not_created(project):
    root, run = project
    python = root / '.venv' / 'Scripts' / 'python.exe'
    python.unlink()
    result, calls, _ = run()
    assert result.returncode == 1 and 'virtual environment is missing' in result.stderr
    assert not calls and not python.exists()
