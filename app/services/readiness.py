"""Read-only deployment checks; XML outages do not disable the stored catalog."""
import sqlite3

from app.api import catalog
from app.models.song import Song
from app.models.song_version import SongVersion
from app.security import admin_credentials_configured
from app.services.corrections import load_corrections
from app.services.database_path import get_database_path
from app.services.virtualdj_source import read_xml_snapshot


def _check_database():
    path = get_database_path()
    connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)
    try:
        if connection.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('SQLite integrity check failed')
        for model in (Song, SongVersion):
            columns = ', '.join(column.name for column in model.__table__.columns)
            connection.execute(f'SELECT {columns} FROM "{model.__tablename__}" LIMIT 0')
    finally:
        connection.close()


def readiness_report(*, include_xml=True):
    checks = {}
    configured = admin_credentials_configured()
    checks['credentials'] = {'ok': configured}
    if not configured:
        checks['credentials']['detail'] = 'Set nonempty ADMIN_USERNAME and ADMIN_PASSWORD; username must not contain a colon.'
    for name, check in (('database', _check_database), ('visibility', catalog._load_settings),
                        ('corrections', load_corrections)):
        try:
            check()
            checks[name] = {'ok': True}
        except (OSError, ValueError, sqlite3.Error) as error:
            detail = str(error)
            if name == 'database':
                detail = 'Database unavailable or incompatible. Check KARAOKE_DB_PATH and permissions; restore a verified backup. ' + detail
            checks[name] = {'ok': False, 'detail': detail}
    ready = all(check['ok'] for check in checks.values())
    if include_xml:
        try:
            root = read_xml_snapshot().root()
            if root.tag != 'VirtualDJ_Database' or root.find('Song') is None:
                raise ValueError('Expected a nonempty VirtualDJ_Database')
            checks['xml'] = {'ok': True}
        except (OSError, ValueError) as error:
            checks['xml'] = {'ok': False, 'detail': 'Check VIRTUALDJ_XML_PATH and read permissions; publish a stable XML export. ' + str(error)}
    xml_ready = checks.get('xml', {}).get('ok', False)
    return {'status': ('ready' if xml_ready or not include_xml else 'degraded') if ready else 'not_ready',
            'ready': ready, 'public_catalog_ready': checks['database']['ok'] and checks['visibility']['ok'],
            'synchronization_ready': ready and xml_ready, 'checks': checks}


def check_production_startup():
    report = readiness_report(include_xml=False)
    if not report['ready']:
        errors = [name + ': ' + check['detail'] for name, check in report['checks'].items() if not check['ok']]
        raise RuntimeError('Production startup checks failed: ' + '; '.join(errors))
