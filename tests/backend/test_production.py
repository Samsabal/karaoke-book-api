"""Deployment checks use temporary databases, XML and isolated configuration."""
import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlmodel import SQLModel, create_engine

from app.api import catalog
from app.services import corrections, readiness
from test_admin_auth import request_app, basic


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    database = tmp_path / 'production.db'
    engine = create_engine('sqlite:///' + str(database))
    SQLModel.metadata.create_all(engine)
    engine.dispose()
    xml = tmp_path / 'database.xml'
    xml.write_text('<VirtualDJ_Database><Song FilePath="Y:/a.mp3"><Infos PlayCount="1"/></Song></VirtualDJ_Database>')
    monkeypatch.setenv('KARAOKE_DB_PATH', str(database))
    monkeypatch.setenv('VIRTUALDJ_XML_PATH', str(xml))
    monkeypatch.setenv('KARAOKE_ENV', 'production')
    monkeypatch.setenv('ADMIN_USERNAME', 'test-admin')
    monkeypatch.setenv('ADMIN_PASSWORD', 'test-only-password')
    return database, xml


def start():
    from app.main import app
    async def run():
        async with app.router.lifespan_context(app):
            pass
    asyncio.run(run())


def test_production_checks_are_read_only_and_skip_xml_dependency(deployment, monkeypatch):
    from app import main
    database, xml = deployment
    paths = [database, corrections.CORRECTIONS_FILE, catalog.VISIBILITY_FILE]
    before = [path.read_bytes() for path in paths]
    xml.unlink()
    initialize = Mock(side_effect=AssertionError('Production must not initialize SQLite'))
    monkeypatch.setattr(main, 'init_db', initialize)
    start()
    initialize.assert_not_called()
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize('failure', ['credentials', 'database_missing', 'database_corrupt', 'schema',
                                    'visibility_missing', 'visibility_invalid', 'corrections_missing', 'corrections_invalid'])
def test_production_rejects_bad_inputs_without_recreating_them(deployment, monkeypatch, failure):
    database, _ = deployment
    paths = [database, corrections.CORRECTIONS_FILE, catalog.VISIBILITY_FILE]
    if failure == 'credentials':
        monkeypatch.delenv('ADMIN_PASSWORD')
    elif failure == 'database_missing':
        database.unlink()
    elif failure == 'database_corrupt':
        database.write_bytes(b'broken')
    elif failure == 'schema':
        import sqlite3
        connection = sqlite3.connect(database)
        connection.execute('ALTER TABLE song DROP COLUMN updated_at')
        connection.close()
    else:
        path = catalog.VISIBILITY_FILE if failure.startswith('visibility') else corrections.CORRECTIONS_FILE
        if failure.endswith('missing'):
            path.unlink()
        else:
            path.write_text('broken')
    before = [path.read_bytes() if path.exists() else None for path in paths]
    with pytest.raises(RuntimeError, match='Production startup checks failed'):
        start()
    assert [path.read_bytes() if path.exists() else None for path in paths] == before


@pytest.mark.parametrize('kind', ['database', 'visibility', 'corrections'])
def test_unreadable_inputs_block_startup(deployment, monkeypatch, kind):
    if kind == 'database':
        monkeypatch.setattr(readiness.sqlite3, 'connect', Mock(side_effect=PermissionError('Denied')))
    else:
        path = catalog.VISIBILITY_FILE if kind == 'visibility' else corrections.CORRECTIONS_FILE
        original = Path.open
        def denied(candidate, *args, **kwargs):
            if candidate == path:
                raise PermissionError('Denied')
            return original(candidate, *args, **kwargs)
        monkeypatch.setattr(Path, 'open', denied)
    with pytest.raises(RuntimeError, match='Production startup checks failed'):
        start()


def test_readiness_is_authenticated_and_health_is_minimal(request_app, deployment):
    assert request_app('/api/readiness')[0] == 401
    status, headers, body = request_app('/api/readiness', authorization=basic())
    report = json.loads(body)
    assert status == 200 and report['status'] == 'ready'
    assert all(check['ok'] for check in report['checks'].values())
    assert headers[b'cache-control'] == b'no-store'
    assert b'test-only-password' not in body
    assert json.loads(request_app('/health')[2]) == {'status': 'ok', 'service': 'karaoke-book'}


@pytest.mark.parametrize('xml_state', ['missing', 'malformed', 'unreadable'])
def test_xml_outage_is_degraded_but_catalog_stays_available(request_app, deployment, monkeypatch, xml_state):
    _, xml = deployment
    if xml_state == 'missing':
        xml.unlink()
    elif xml_state == 'malformed':
        xml.write_text('<broken')
    else:
        original = Path.open
        def denied(candidate, *args, **kwargs):
            if candidate == xml:
                raise PermissionError('Denied')
            return original(candidate, *args, **kwargs)
        monkeypatch.setattr(Path, 'open', denied)
    status, _, body = request_app('/api/readiness', authorization=basic())
    report = json.loads(body)
    assert status == 200 and report['status'] == 'degraded'
    assert report['ready'] and report['public_catalog_ready']
    assert not report['checks']['xml']['ok'] and not report['synchronization_ready']
    assert request_app('/api/catalog/songs')[0] == 200
    assert request_app('/health')[0] == 200


def test_runtime_configuration_loss_reports_unready(request_app, deployment):
    catalog.VISIBILITY_FILE.unlink()
    status, _, body = request_app('/api/readiness', authorization=basic())
    report = json.loads(body)
    assert status == 503 and not report['ready'] and not report['public_catalog_ready']
    assert 'Restore a verified backup' in report['checks']['visibility']['detail']
    assert request_app('/api/catalog/songs')[0] == 500
    assert request_app('/health')[0] == 200


def test_invalid_environment_is_rejected(deployment, monkeypatch):
    monkeypatch.setenv('KARAOKE_ENV', 'prodution')
    with pytest.raises(RuntimeError, match='KARAOKE_ENV'):
        start()
