"""Maintenance tests use temporary SQLite/JSON/backup/lock files only."""
import json
from pathlib import Path
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app import backup as command
from app.api import catalog
from app.services import backup, corrections, database_path, writer_coordination


def seed(path, title='Original', plays=5):
    path.parent.mkdir(parents=True,exist_ok=True)
    connection=sqlite3.connect(path)
    try:
        connection.execute('CREATE TABLE IF NOT EXISTS tracks(title TEXT, plays INTEGER)')
        connection.execute('DELETE FROM tracks')
        connection.execute('INSERT INTO tracks VALUES (?,?)',(title,plays))
        connection.commit()
    finally:
        connection.close()


def state(paths):
    database,correction,visibility=paths
    rows=None
    if database.exists():
        connection=sqlite3.connect(database.as_uri()+'?mode=ro',uri=True)
        try: rows=connection.execute('SELECT * FROM tracks').fetchall()
        finally: connection.close()
    return rows,correction.read_bytes() if correction.exists() else None,visibility.read_bytes() if visibility.exists() else None


@pytest.fixture
def data(tmp_path,monkeypatch):
    database=tmp_path/'data'/'catalog.db'
    monkeypatch.setenv('KARAOKE_DB_PATH',str(database))
    seed(database)
    corrections.save_correction(r'Y:\a.mp3','Original Artist','Original Title')
    catalog.put_catalog_visibility(catalog.CatalogVisibility(excluded_folders=[r'Y:\Hidden']))
    catalog.put_version_overrides(catalog.VersionOverrides(version_overrides={r'Y:\Hidden\a.mp3':'include'}))
    paths=(database,corrections.CORRECTIONS_FILE,catalog.VISIBILITY_FILE)
    return paths,tmp_path/'backup-sets'


def test_database_configuration_is_independent_of_working_directory(tmp_path,monkeypatch):
    monkeypatch.setattr(database_path,'PROJECT_ROOT',tmp_path)
    monkeypatch.delenv('KARAOKE_DB_PATH',raising=False)
    other=tmp_path/'other'
    other.mkdir()
    monkeypatch.chdir(other)
    assert database_path.get_database_path()==tmp_path/'karaoke.db'
    monkeypatch.setenv('KARAOKE_DB_PATH','nested/custom.db')
    assert database_path.get_database_path()==tmp_path/'nested'/'custom.db'
    monkeypatch.setenv('KARAOKE_DB_PATH',str(tmp_path/'absolute.db'))
    assert database_path.get_database_path()==tmp_path/'absolute.db'


def test_backup_restore_and_safety_set(data):
    paths,directory=data
    original=state(paths)
    saved=backup.create_backup(directory)
    manifest=backup.validate_backup(saved)
    assert all(entry['present'] for entry in manifest['files'].values())
    assert all(entry['integrity']=='ok' and len(entry['sha256'])==64 for entry in manifest['files'].values())
    assert manifest['files']['database']['original_path']==str(paths[0])
    before_manifest=(saved/'manifest.json').read_bytes()
    seed(paths[0],'Later',99)
    corrections.save_correction(r'Y:\later.mp3','Later','Title')
    catalog.put_catalog_visibility(catalog.CatalogVisibility(excluded_folders=[]))
    before_restore=state(paths)
    result=backup.restore_backup(saved,confirm='RESTORE',offline=True,safety_directory=directory)
    assert state(paths)==original
    safety=Path(result['safety_backup'])
    assert backup.validate_backup(safety)['purpose']=='pre_restore'
    assert state(tuple(safety/name for name in backup.FILES.values()))==before_restore
    assert (saved/'manifest.json').read_bytes()==before_manifest
    assert len(list(directory.iterdir()))==2


@pytest.mark.parametrize('present',[(False,True,True),(True,False,True),(True,True,False),(False,False,False)])
def test_missing_state_is_preserved_without_creating_source_files(data,present):
    paths,directory=data
    for path,exists in zip(paths,present):
        if not exists: path.unlink()
    original=state(paths)
    saved=backup.create_backup(directory)
    manifest=backup.validate_backup(saved)
    assert [entry['present'] for entry in manifest['files'].values()]==list(present)
    assert tuple(path.exists() for path in paths)==present
    seed(paths[0],'New',99)
    paths[1].write_text('{}')
    paths[2].write_text('{}')
    backup.restore_backup(saved,confirm='RESTORE',offline=True,safety_directory=directory)
    assert state(paths)==original
    assert tuple(path.exists() for path in paths)==present


def test_backup_uses_sqlite_api_and_captures_committed_wal(data):
    paths,directory=data
    connection=sqlite3.connect(paths[0])
    try:
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute("UPDATE tracks SET plays=12")
        connection.commit()
        assert Path(str(paths[0])+'-wal').exists()
        saved=backup.create_backup(directory)
        assert state(tuple(saved/name for name in backup.FILES.values()))[0]==[('Original',12)]
        assert not Path(str(saved/'karaoke.db')+'-wal').exists()
        with pytest.raises(backup.BackupError,match='sidecar'):
            backup.restore_backup(saved,confirm='RESTORE',offline=True,safety_directory=directory)
    finally:
        connection.close()


def test_backup_waits_for_complete_coordinated_writer(data):
    paths,directory=data
    started=Event()
    def take_backup():
        started.set()
        return backup.create_backup(directory)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with writer_coordination.catalog_writer():
            seed(paths[0],'Coordinated',17)
            pending=pool.submit(take_backup)
            assert started.wait(5)
            assert not pending.done()
            corrections.save_correction(r'Y:\coordinated.mp3','Coordinated','Title')
            expected=state(paths)
        saved=pending.result(timeout=10)
    assert state(tuple(saved/name for name in backup.FILES.values()))==expected


@pytest.mark.parametrize('filename',['karaoke.db','manual_corrections.json','catalog_visibility.json','manifest.json','manifest.sha256'])
def test_corrupt_backup_rejected_before_target_changes(data,filename):
    paths,directory=data
    saved=backup.create_backup(directory)
    (saved/filename).write_bytes(b'corrupted')
    before=state(paths)
    with pytest.raises(backup.BackupError):
        backup.validate_backup(saved)
    with pytest.raises(backup.BackupError):
        backup.restore_backup(saved,confirm='RESTORE',offline=True,safety_directory=directory)
    assert state(paths)==before
    assert len(list(directory.iterdir()))==1


def test_never_overwrites_existing_sets(data,monkeypatch):
    _,directory=data
    monkeypatch.setattr(backup,'_new_set_name',lambda:'same-name')
    saved=backup.create_backup(directory)
    before={p.name:p.read_bytes() for p in saved.iterdir()}
    with pytest.raises(FileExistsError): backup.create_backup(directory)
    assert {p.name:p.read_bytes() for p in saved.iterdir()}==before


@pytest.mark.parametrize('offline,confirm',[(False,'RESTORE'),(True,None),(True,'yes')])
def test_restore_requires_explicit_offline_confirmation(data,offline,confirm):
    paths,directory=data
    saved=backup.create_backup(directory)
    before=state(paths)
    with pytest.raises(backup.BackupError,match='--offline'):
        backup.restore_backup(saved,confirm=confirm,offline=offline,safety_directory=directory)
    assert state(paths)==before and len(list(directory.iterdir()))==1


def test_restore_rejects_an_active_sqlite_transaction(data):
    paths,directory=data
    saved=backup.create_backup(directory)
    connection=sqlite3.connect(paths[0])
    try:
        connection.execute('BEGIN IMMEDIATE')
        with pytest.raises(backup.BackupError,match='in use'):
            backup.restore_backup(saved,confirm='RESTORE',offline=True,safety_directory=directory)
    finally:
        connection.rollback()
        connection.close()


@pytest.mark.parametrize('failure',['stage','replace'])
def test_restore_failure_recovers_previous_data_and_retains_safety_backup(data,monkeypatch,failure):
    paths,directory=data
    saved=backup.create_backup(directory)
    seed(paths[0],'Current',44)
    corrections.save_correction(r'Y:\current.mp3','Current','Title')
    before=state(paths)
    with monkeypatch.context() as patch:
        if failure=='stage':
            def fail(*args): raise OSError('Staging failed')
            patch.setattr(backup,'_stage',fail)
        else:
            replace=backup.os.replace
            failed=False
            def fail(source,destination):
                nonlocal failed
                if Path(destination)==paths[1] and not failed:
                    failed=True
                    raise OSError('Replacement failed')
                return replace(source,destination)
            patch.setattr(backup.os,'replace',fail)
        with pytest.raises(backup.BackupError,match='previous data restored'):
            backup.restore_backup(saved,confirm='RESTORE',offline=True,safety_directory=directory)
    assert state(paths)==before
    assert len(list(directory.iterdir()))==2
    assert all(backup.validate_backup(folder) for folder in directory.iterdir())
    assert not list(paths[0].parent.glob('*.restore.tmp'))
    assert backup.create_backup(directory)  # Failure released the shared writer gate.


def test_failed_rollback_retains_a_recoverable_safety_set(data,monkeypatch):
    paths,directory=data
    saved=backup.create_backup(directory)
    seed(paths[0],'Current',44)
    before=state(paths)
    replace=backup.os.replace
    calls=0
    def fail(source,destination):
        nonlocal calls
        calls+=1
        if calls>=2: raise OSError('Storage failure')
        return replace(source,destination)
    with monkeypatch.context() as patch:
        patch.setattr(backup.os,'replace',fail)
        with pytest.raises(backup.BackupError,match='rollback failed'):
            backup.restore_backup(saved,confirm='RESTORE',offline=True,safety_directory=directory)
    safety=next(folder for folder in directory.iterdir() if folder!=saved)
    assert backup.validate_backup(safety)['purpose']=='pre_restore'
    backup.restore_backup(safety,confirm='RESTORE',offline=True,safety_directory=directory)
    assert state(paths)==before


def test_restore_corrupt_current_files_preserves_forensic_safety_copies(data):
    paths,directory=data
    original=state(paths)
    saved=backup.create_backup(directory)
    for path in paths: path.write_bytes(b'broken current data')
    result=backup.restore_backup(saved,confirm='RESTORE',offline=True,safety_directory=directory)
    assert state(paths)==original
    safety=Path(result['safety_backup'])
    manifest=json.loads((safety/'manifest.json').read_text())
    assert all(entry['integrity']=='invalid' for entry in manifest['files'].values())
    assert all((safety/name).read_bytes()==b'broken current data' for name in backup.FILES.values())
    with pytest.raises(backup.BackupError): backup.validate_backup(safety)


def test_backup_failure_is_incomplete_and_releases_writer_gate(data,monkeypatch):
    paths,directory=data
    with monkeypatch.context() as patch:
        def fail(*args): raise OSError('Disk full')
        patch.setattr(backup,'_write_new',fail)
        with pytest.raises(backup.BackupError,match='incomplete set'):
            backup.create_backup(directory)
    incomplete=next(directory.iterdir())
    with pytest.raises(backup.BackupError): backup.validate_backup(incomplete)
    assert backup.create_backup(directory)
    assert getattr(writer_coordination._state,'depth',0)==0


def test_maintenance_commands_use_configured_temporary_data(data,capsys):
    paths,directory=data
    before=state(paths)
    assert command.main(['backup','--directory',str(directory)])==0
    saved=Path(capsys.readouterr().out.strip())
    assert command.main(['verify',str(saved)])==0
    assert 'format_version' in capsys.readouterr().out
    assert command.main(['restore',str(saved)])==1
    assert '--offline' in capsys.readouterr().err
    assert state(paths)==before
    assert command.main(['restore',str(saved),'--offline','--confirm','RESTORE','--safety-directory',str(directory)])==0
    assert 'safety_backup' in capsys.readouterr().out
