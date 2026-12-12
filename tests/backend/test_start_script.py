"""Temporary project startup with secure prompts and server execution mocked."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'start.ps1'
POWERSHELL = shutil.which('powershell.exe')
pytestmark = pytest.mark.skipif(not POWERSHELL, reason='Windows PowerShell required')

MOCKS = r'''
function Read-Host {
    param($Prompt, [switch]$AsSecureString)
    if ($AsSecureString) {
        Add-Content -LiteralPath $env:START_LOG -Value 'secure password prompt'
        if ($env:START_CASE -eq 'empty_password') { return (New-Object Security.SecureString) }
        return (ConvertTo-SecureString 'temporary-prompt-secret' -AsPlainText -Force)
    }
    Add-Content -LiteralPath $env:START_LOG -Value 'username prompt'
    return 'prompted-admin'
}
function Invoke-StartupPython {
    param([string]$Command, [string[]]$Arguments)
    $entry = @{command=$Command; arguments=$Arguments; cwd=(Get-Location).Path;
               environment=$env:KARAOKE_ENV; database=$env:KARAOKE_DB_PATH; xml=$env:VIRTUALDJ_XML_PATH;
               credentialsPresent=[bool]($env:ADMIN_USERNAME -and $env:ADMIN_PASSWORD)}
    Add-Content -LiteralPath $env:START_LOG -Value ($entry | ConvertTo-Json -Compress)
    if ($Arguments -contains '-c') {
        if ($env:START_CASE -eq 'preflight_ctrl_c') { return 130 }
        if ($env:START_CASE -eq 'preflight_failure') { return 1 }
        if ($env:START_CASE -eq 'xml_missing') { Write-Host 'xml: temporarily unavailable' }
        return 0
    }
    switch ($env:START_CASE) {
        'server_failure' { return 3 }
        'ctrl_c' { return 130 }
        'windows_ctrl_c' { return -1073741510 }
        'pipeline_stop' { throw (New-Object System.Management.Automation.PipelineStoppedException) }
    }
    return 0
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
    start = text.index('function Invoke-StartupPython')
    end = text.index('$previousUsername')
    # Keep script control flow/cleanup intact; replace only external I/O helpers.
    text = text[:start] + MOCKS + text[end:]
    cleanup_probe = r'''
    if ($env:ADMIN_USERNAME -ne $previousUsername -or $env:ADMIN_PASSWORD -ne $previousPassword -or $env:KARAOKE_ENV -ne $previousEnvironment) {
        throw 'Environment was not restored'
    }
    [IO.File]::AppendAllText($env:START_LOG, ('restored location|' + $ExecutionContext.SessionState.Path.CurrentLocation.Path + [Environment]::NewLine))
'''
    text = text.replace('if ($locationPushed) { Pop-Location }', 'if ($locationPushed) { Pop-Location }\n' + cleanup_probe)
    (scripts / 'start.ps1').write_text(text)
    for name in ('karaoke.db', 'manual_corrections.json', 'catalog_visibility.json'):
        (root / name).write_bytes(b'preserve existing data')
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    log = tmp_path / 'commands.log'
    def run(case='success', credentials=True, port=None):
        env = os.environ.copy()
        for key in ('ADMIN_USERNAME', 'ADMIN_PASSWORD', 'KARAOKE_ENV', 'KARAOKE_DB_PATH', 'VIRTUALDJ_XML_PATH'):
            env.pop(key, None)
        env.update(START_CASE=case, START_LOG=str(log), KARAOKE_ENV='development',
                   KARAOKE_DB_PATH='data/custom.db', VIRTUALDJ_XML_PATH='sources/custom.xml')
        if credentials:
            env.update(ADMIN_USERNAME='existing-admin', ADMIN_PASSWORD='temporary-existing-secret')
        if case == 'bad_username':
            env['ADMIN_USERNAME'] = 'bad:name'
        args = [POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', str(scripts / 'start.ps1')]
        if port is not None:
            args += ['-Port', str(port)]
        result = subprocess.run(args, cwd=elsewhere, env=env, capture_output=True, text=True, timeout=30)
        entries = log.read_text().splitlines() if log.exists() else []
        return result, entries
    return root, elsewhere, run


@pytest.mark.parametrize('port', [None, 8123])
def test_safe_server_arguments_paths_credentials_and_cleanup(project, port):
    root, elsewhere, run = project
    before = {path.name: path.read_bytes() for path in root.glob('*') if path.is_file()}
    result, lines = run(port=port)
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in lines if line.startswith('{')]
    assert len(calls) == 2
    assert all(call['command'] == str(root / '.venv' / 'Scripts' / 'python.exe') for call in calls)
    assert all(call['cwd'] == str(root) and call['environment'] == 'production' for call in calls)
    assert all(call['database'] == 'data/custom.db' and call['xml'] == 'sources/custom.xml' for call in calls)
    assert all(call['credentialsPresent'] for call in calls)
    assert 'readiness_report' in calls[0]['arguments'][1]
    args = calls[1]['arguments']
    assert args == ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', str(port or 8000),
                    '--workers', '1', '--lifespan', 'on']
    assert not any('prompt' in line for line in lines)
    assert 'restored location|' + str(elsewhere) in lines
    assert {path.name: path.read_bytes() for path in root.glob('*') if path.is_file()} == before
    assert 'temporary-existing-secret' not in result.stdout + result.stderr + '\n'.join(lines)


def test_missing_credentials_are_prompted_securely_and_not_logged(project):
    _, _, run = project
    result, lines = run(credentials=False)
    assert result.returncode == 0, result.stderr
    assert 'secure password prompt' in lines and 'username prompt' in lines
    assert 'temporary-prompt-secret' not in result.stdout + result.stderr + '\n'.join(lines)


@pytest.mark.parametrize('case', ['ctrl_c', 'windows_ctrl_c', 'pipeline_stop', 'xml_missing'])
def test_graceful_stop_and_nonblocking_xml_outage(project, case):
    _, elsewhere, run = project
    result, lines = run(case)
    assert result.returncode == 0, result.stderr
    assert 'restored location|' + str(elsewhere) in lines


def test_preflight_interrupt_does_not_launch_server(project):
    _, elsewhere, run = project
    result, lines = run('preflight_ctrl_c')
    assert result.returncode == 0, result.stderr
    assert len([line for line in lines if line.startswith('{')]) == 1
    assert 'restored location|' + str(elsewhere) in lines


@pytest.mark.parametrize('case,message', [('preflight_failure', 'Startup checks failed'),
    ('server_failure', 'Uvicorn exited with code 3'), ('bad_username', 'contain no colon'),
    ('empty_password', 'must be nonempty')])
def test_failures_are_clear_and_cleanup_runs(project, case, message):
    _, elsewhere, run = project
    result, lines = run(case, credentials=case != 'empty_password')
    assert result.returncode != 0 and message in result.stderr
    assert 'restored location|' + str(elsewhere) in lines
    if case == 'preflight_failure':
        assert len([line for line in lines if line.startswith('{')]) == 1


def test_missing_virtual_environment_is_not_created(project):
    root, _, run = project
    (root / '.venv' / 'Scripts' / 'python.exe').unlink()
    result, lines = run(credentials=False)
    assert result.returncode == 1 and 'Run scripts/setup.ps1' in result.stderr
    assert not any('prompt' in line for line in lines)
    assert not (root / '.venv' / 'Scripts' / 'python.exe').exists()


@pytest.mark.parametrize('port', [0, 65536])
def test_invalid_port_never_starts_server(project, port):
    _, _, run = project
    result, lines = run(port=port)
    assert result.returncode != 0 and not lines


def test_real_python_wrapper_allows_normal_stderr_logging(tmp_path):
    text = SCRIPT.read_text()
    helper = text[text.index('function Invoke-StartupPython'):text.index('$previousUsername')]
    interpreter = sys.executable.replace("'", "''")
    probe = tmp_path / 'logging-probe.ps1'
    probe.write_text("$ErrorActionPreference = 'Stop'\n" + helper +
                     "\n$code = @'\nimport sys\nprint('normal log', file=sys.stderr)\n'@\n" +
                     "$result = Invoke-StartupPython -Command '" + interpreter + "' -Arguments @('-B', '-c', $code)\n" +
                     "Write-Host ('exit=' + $result)\nexit $result\n")
    result = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-File', str(probe)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0 and 'exit=0' in result.stdout, result.stderr
    assert 'normal log' in result.stderr
