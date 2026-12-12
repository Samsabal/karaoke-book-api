"""Configuration-loss recovery tests never access production settings or SQLite."""
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app import configuration
from app.api import catalog, validation
from app.services import corrections, sync_executor
from app.services.configuration import ConfigurationError
from test_public_catalog import public_api
from test_sync_executor import sync, snapshot
from test_bulk_corrections import bulk
from test_metadata_edit import edit, request as edit_request, snapshot as edit_snapshot


def lose(path, kind, monkeypatch):
    if kind == 'missing':
        path.unlink()
    elif kind == 'invalid':
        path.write_text('broken JSON')
    else:
        original = Path.open
        def denied(candidate, *args, **kwargs):
            if candidate == path:
                raise PermissionError('Access denied')
            return original(candidate, *args, **kwargs)
        monkeypatch.setattr(Path, 'open', denied)


@pytest.mark.parametrize('kind', ['missing', 'invalid', 'unreadable'])
def test_public_access_fails_closed_and_admin_writes_cannot_reset(public_api, monkeypatch, kind):
    request, path = public_api
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        lose(path, kind, patch)
        status, data = request()
        assert status == 500 and 'songs' not in data
        for action in (catalog.get_catalog_visibility, catalog.get_version_overrides,
                       lambda: catalog.put_catalog_visibility(catalog.CatalogVisibility(excluded_folders=[])),
                       lambda: catalog.put_version_overrides(catalog.VersionOverrides(version_overrides={}))):
            with pytest.raises(HTTPException) as error:
                action()
            assert error.value.status_code == 500
            assert 'Restore a verified backup' in error.value.detail
    if kind == 'missing':
        assert not path.exists()
    else:
        assert path.read_bytes() == (b'broken JSON' if kind == 'invalid' else before)


@pytest.mark.parametrize('kind', ['missing', 'invalid', 'unreadable'])
def test_lost_corrections_block_sync_without_changes(sync, monkeypatch, kind):
    session, _, _, _ = sync
    before = snapshot(session)
    target = corrections.CORRECTIONS_FILE
    lose(target, kind, monkeypatch)
    with pytest.raises(ConfigurationError, match='Restore a verified backup'):
        sync_executor.execute_virtualdj_sync(session)
    assert snapshot(session) == before
    if kind == 'missing':
        assert not target.exists()


def test_missing_corrections_block_single_save_before_database_changes(bulk, monkeypatch):
    session, target, records = bulk
    target.unlink()
    apply = Mock(side_effect=AssertionError('Must not write SQLite'))
    monkeypatch.setattr(validation, '_apply_song_resolution', apply)
    with pytest.raises(HTTPException) as error:
        validation.resolve_song(validation.SongCorrection(filepath=records[0]['filepath'], artist='A', title='T'), session)
    assert 'Restore a verified backup' in error.value.detail
    apply.assert_not_called()
    assert not target.exists()


def test_missing_corrections_block_metadata_edit_with_recovery_guidance(edit):
    session, target, paths = edit
    before = edit_snapshot(session)
    target.unlink()
    with pytest.raises(HTTPException) as error:
        validation.edit_song_metadata(edit_request(paths), session)
    assert 'Restore a verified backup' in error.value.detail
    assert edit_snapshot(session) == before and not target.exists()


def test_missing_corrections_block_bulk_save_with_recovery_guidance(bulk):
    session, target, records = bulk
    before = edit_snapshot(session)
    target.unlink()
    with pytest.raises(HTTPException) as error:
        validation.resolve_songs(validation.BulkSongCorrection(
            filepaths=[row['filepath'] for row in records], artist='A', title='T'), session)
    assert 'Restore a verified backup' in error.value.detail
    assert edit_snapshot(session) == before and not target.exists()


def test_initialization_requires_confirmation_and_preserves_existing_bytes():
    targets = [corrections.CORRECTIONS_FILE, catalog.VISIBILITY_FILE]
    for path in targets:
        path.unlink()
    assert configuration.main(['init']) == 1
    assert all(not path.exists() for path in targets)
    assert configuration.main(['init', '--confirm', 'INITIALIZE']) == 0
    assert corrections.load_corrections() == {}
    assert catalog._load_settings() == {'excluded_folders': [], 'version_overrides': {}}
    corrections.save_correction('Y:/a.mp3', 'Artist', 'Title')
    catalog.VISIBILITY_FILE.write_text('{"excluded_folders": [], "custom": 7}')
    before = [path.read_bytes() for path in targets]
    assert configuration.main(['init', '--confirm', 'INITIALIZE']) == 0
    assert [path.read_bytes() for path in targets] == before


def test_initialization_validates_existing_files_before_creating_anything():
    corrections.CORRECTIONS_FILE.unlink()
    catalog.VISIBILITY_FILE.write_text('invalid')
    assert configuration.main(['init', '--confirm', 'INITIALIZE']) == 1
    assert not corrections.CORRECTIONS_FILE.exists()
    assert catalog.VISIBILITY_FILE.read_text() == 'invalid'


def test_initialization_failure_removes_partial_new_files(monkeypatch):
    targets = [corrections.CORRECTIONS_FILE, catalog.VISIBILITY_FILE]
    for path in targets:
        path.unlink()
    link = configuration.os.link
    def fail_second(source, target):
        if target == targets[1]:
            raise OSError('Disk failure')
        link(source, target)
    monkeypatch.setattr(configuration.os, 'link', fail_second)
    assert configuration.main(['init', '--confirm', 'INITIALIZE']) == 1
    assert all(not path.exists() for path in targets)
    assert not list(targets[0].parent.glob('*.init.tmp'))


def test_initialization_never_overwrites_a_concurrently_created_file(monkeypatch):
    target = catalog.VISIBILITY_FILE
    target.unlink()
    before = corrections.CORRECTIONS_FILE.read_bytes()
    link = configuration.os.link
    def race(source, destination):
        target.write_text('{"excluded_folders": ["Y:/Hidden"]}')
        link(source, destination)
    monkeypatch.setattr(configuration.os, 'link', race)
    assert configuration.main(['init', '--confirm', 'INITIALIZE']) == 1
    assert catalog._load_settings()['excluded_folders'] == ['Y:/Hidden']
    assert corrections.CORRECTIONS_FILE.read_bytes() == before


@pytest.mark.parametrize('contents', ['[]', '{"x":{}}', '{"x":{"artist":"","title":"T"}}'])
def test_invalid_corrections_cannot_be_overwritten(contents):
    path = corrections.CORRECTIONS_FILE
    path.write_text(contents)
    with pytest.raises(ConfigurationError):
        corrections.save_correction('Y:/a.mp3', 'A', 'T')
    assert path.read_text() == contents
