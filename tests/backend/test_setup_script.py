"""Run setup in a temporary project; mock native installers, never use network/data."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'setup.ps1'
POWERSHELL = shutil.which('powershell.exe')
pytestmark = pytest.mark.skipif(not POWERSHELL, reason='Windows PowerShell required')

MOCKS = r'''
function Get-Command {
    param($Name, $CommandType, $ErrorAction)
    if ($env:SETUP_CASE -eq 'missing_git' -and $Name -eq 'git.exe') { return }
    if ($env:SETUP_CASE -eq 'missing_python' -and $Name -ne 'git.exe') { return }
    [pscustomobject]@{Source=$Name}
}
function Invoke-SetupCommand {
    param([string]$Command, [string[]]$Arguments)
    Add-Content -LiteralPath $env:SETUP_LOG -Value ($Command + '|' + ($Arguments -join '|'))
    if ($Command -eq 'git.exe') { 'git version test'; return }
    if ($Arguments -contains '-c') {
        if ($env:SETUP_CASE -eq 'old_python') { '3.10'; return }
        if ($env:SETUP_CASE -eq 'broken_venv' -and $Command -like '*python.exe' -and $Command -like '*.venv*') {
            throw 'Missing interpreter'
        }
        '3.11'; return
    }
    if ($Arguments -contains 'venv') {
        if ($env:SETUP_CASE -eq 'venv_failure') { throw 'Virtual environment creation failed' }
        $directory = Join-Path $Arguments[-1] 'Scripts'
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $directory 'python.exe') -Value 'temporary mock interpreter'
        return
    }
    if ($Arguments -contains 'pip') {
        if ($env:SETUP_CASE -eq 'pip_failure') { throw 'pip failed (exit 5)' }
        'Dependencies satisfied (mock)'; return
    }
    throw 'Unexpected installer command'
}
'''


@pytest.fixture
def project(tmp_path):
    root = tmp_path / 'project with spaces'
    scripts = root / 'scripts'
    scripts.mkdir(parents=True)
    text = SCRIPT.read_text()
    start = text.index('function Invoke-SetupCommand')
    end = text.index('function Test-SetupPython')
    (scripts / 'setup.ps1').write_text(text[:start] + MOCKS + text[end:])
    (root / 'requirements.txt').write_text('fastapi\n')
    elsewhere = tmp_path / 'other working directory'
    elsewhere.mkdir()
    log = tmp_path / 'commands.log'
    def run(case='success', database=None):
        env = os.environ.copy()
        env.pop('KARAOKE_DB_PATH', None)
        env.update(SETUP_CASE=case, SETUP_LOG=str(log))
        if database is not None:
            env['KARAOKE_DB_PATH'] = database
        return subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                               '-File', str(scripts / 'setup.ps1')], cwd=elsewhere, env=env,
                              capture_output=True, text=True, timeout=30)
    return root, log, run


def test_repeat_runs_resolve_root_and_preserve_existing_data(project):
    root, log, run = project
    paths = [root / name for name in ('karaoke.db', 'manual_corrections.json', 'catalog_visibility.json')]
    for path in paths:
        path.write_bytes(b'preserve existing bytes, even if invalid')
    before = [path.read_bytes() for path in paths]
    for _ in range(2):
        result = run()
        assert result.returncode == 0, result.stderr
        assert str(root / 'karaoke.db') in result.stdout
        assert '--offline --confirm RESTORE' in result.stdout
        assert 'PRESENT (unchanged; integrity not checked)' in result.stdout
    assert [path.read_bytes() for path in paths] == before
    commands = log.read_text()
    assert commands.count('|venv|') == 1
    assert commands.count('|pip|install|-r|') == 2
    assert str(root / 'requirements.txt') in commands
    assert 'uvicorn' not in commands and 'app.backup' not in commands


def test_missing_data_is_reported_but_never_created(project):
    root, _, run = project
    result = run(database='data/custom.db')
    assert result.returncode == 0, result.stderr
    assert str(root / 'data' / 'custom.db') in result.stdout
    assert result.stdout.count('MISSING:') == 3
    assert not (root / 'data').exists()
    assert not (root / 'manual_corrections.json').exists()
    assert not (root / 'catalog_visibility.json').exists()


@pytest.mark.parametrize('case,message', [
    ('missing_git', 'Git is required'), ('missing_python', 'Python 3.11+ is required'),
    ('old_python', 'Python 3.11+ is required'), ('venv_failure', 'creation failed'),
    ('pip_failure', 'pip failed'), ('broken_venv', 'Missing interpreter'),
    ('incomplete_venv', '.venv is incomplete'), ('missing_requirements', 'Missing requirements.txt'),
])
def test_failures_have_nonzero_exit_and_preserve_files(project, case, message):
    root, _, run = project
    protected = root / 'manual_corrections.json'
    protected.write_text('unchanged')
    if case in ('broken_venv', 'incomplete_venv'):
        scripts = root / '.venv' / 'Scripts'
        scripts.mkdir(parents=True)
        if case == 'broken_venv':
            (scripts / 'python.exe').write_text('keep broken environment')
    if case == 'missing_requirements':
        (root / 'requirements.txt').unlink()
    result = run(case)
    assert result.returncode != 0
    assert 'Setup failed:' in result.stderr and message in result.stderr
    assert protected.read_text() == 'unchanged'
    if case == 'broken_venv':
        assert (root / '.venv' / 'Scripts' / 'python.exe').read_text() == 'keep broken environment'


def test_real_command_wrapper_checks_native_exit_codes(tmp_path):
    text = SCRIPT.read_text()
    helper = text[text.index('function Invoke-SetupCommand'):text.index('function Test-SetupPython')]
    script = tmp_path / 'native-check.ps1'
    script.write_text(helper + "\ntry { Invoke-SetupCommand -Command cmd.exe -Arguments @('/c', 'exit', '7'); exit 0 } catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }")
    result = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-File', str(script)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 1 and 'exit 7' in result.stderr
