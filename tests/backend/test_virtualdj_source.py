"""Shared XML configuration tests never access live XML or databases."""
from unittest.mock import Mock, MagicMock

import pytest
from fastapi import HTTPException
from sqlmodel import SQLModel, Session, create_engine

import import_virtualdj
from app.api import validation
from app.services import importer, virtualdj_source as source


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(source, 'PROJECT_ROOT', tmp_path)
    monkeypatch.delenv('VIRTUALDJ_XML_PATH', raising=False)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    return tmp_path


def write_xml(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('<VirtualDJ_Database><Song FilePath="Y:\\Opaque.zip"><Infos PlayCount="12"/></Song></VirtualDJ_Database>')


def test_default_and_relative_paths_are_project_relative(project, monkeypatch):
    write_xml(project/'database.xml')
    assert source.get_virtualdj_xml_path() == project/'database.xml'
    assert importer.read_virtualdj_database()[0]['play_count'] == 12
    write_xml(project/'sources'/'custom.xml')
    monkeypatch.setenv('VIRTUALDJ_XML_PATH', 'sources/custom.xml')
    assert source.get_virtualdj_xml_path() == project/'sources'/'custom.xml'
    assert importer.read_virtualdj_database()[0]['filename'] == 'Opaque.zip'
    assert importer.read_virtualdj_database('database.xml')[0]['play_count'] == 12


def test_absolute_override_and_validation_use_same_reader(project, monkeypatch):
    path=project/'external.xml'
    write_xml(path)
    monkeypatch.setenv('VIRTUALDJ_XML_PATH',str(path))
    assert source.get_virtualdj_xml_path() == path
    assert validation._read_virtualdj_source() == importer.read_virtualdj_database()
    assert validation.get_source_folders()['plays'] == 12


@pytest.mark.parametrize('failure',['missing','permission','malformed'])
def test_clear_reader_errors(project,monkeypatch,failure):
    path=project/'database.xml'
    if failure=='permission':
        write_xml(path)
        monkeypatch.setattr(source.Path,'open',Mock(side_effect=PermissionError('Access denied')))
    elif failure=='malformed':
        path.write_text('<broken')
    with pytest.raises(source.VirtualDJSourceError) as error:
        importer.read_virtualdj_database()
    assert str(path) in str(error.value)
    assert {'missing':'not found','permission':'Could not read','malformed':'Invalid'}[failure] in str(error.value)


@pytest.mark.parametrize('endpoint', ['folders','stats','unresolved','groups','duplicates','resolve','bulk'])
def test_validation_endpoints_report_source_failure(project,endpoint):
    engine=create_engine('sqlite://')
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        calls={
            'folders':validation.get_source_folders,
            'stats':lambda:validation.get_validation_stats(session),
            'unresolved':lambda:validation.get_unresolved_songs(session=session),
            'groups':lambda:validation.get_unresolved_duplicate_groups(session=session),
            'duplicates':lambda:validation.get_unresolved_duplicates('Y:/a.mp3',session),
            'resolve':lambda:validation.resolve_song(validation.SongCorrection(filepath='Y:/a.mp3',artist='A',title='T'),session),
            'bulk':lambda:validation.resolve_songs(validation.BulkSongCorrection(filepaths=['Y:/a.mp3'],artist='A',title='T'),session),
        }
        with pytest.raises(HTTPException) as error:
            calls[endpoint]()
        assert error.value.status_code==500
        assert 'VirtualDJ XML source not found' in error.value.detail
    engine.dispose()


def test_cli_uses_configured_source_and_preserves_flags(project,monkeypatch):
    path=project/'custom.xml'
    write_xml(path)
    monkeypatch.setenv('VIRTUALDJ_XML_PATH', str(path))
    monkeypatch.setattr('sys.argv',['import_virtualdj.py','--played-only','--limit','1'])
    initialize=Mock()
    imported=Mock(return_value={'processed':1,'imported':1,'skipped':0})
    session=MagicMock()
    monkeypatch.setattr(import_virtualdj,'init_db',initialize)
    monkeypatch.setattr(import_virtualdj,'Session',session)
    monkeypatch.setattr(import_virtualdj,'import_songs',imported)
    import_virtualdj.main()
    initialize.assert_called_once()
    assert imported.call_args.kwargs['played_only'] is True
    assert imported.call_args.kwargs['songs'][0]['play_count']==12
    assert imported.call_args.kwargs['batch_size']==500


def test_cli_source_failure_precedes_database_access(project,monkeypatch,capsys):
    monkeypatch.setattr('sys.argv',['import_virtualdj.py'])
    initialize=Mock(side_effect=AssertionError('Must not initialize database'))
    monkeypatch.setattr(import_virtualdj,'init_db',initialize)
    with pytest.raises(SystemExit) as error:
        import_virtualdj.main()
    assert error.value.code==1
    assert 'VirtualDJ XML source not found' in capsys.readouterr().err
    initialize.assert_not_called()
