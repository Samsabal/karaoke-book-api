"""Exercise the API through ASGI with temporary settings; no live data access."""
import asyncio
import json
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from app.api import catalog


@pytest.fixture
def api(tmp_path, monkeypatch):
    target = tmp_path / 'catalog_visibility.json'
    target.write_text('{}')
    monkeypatch.setattr(catalog, 'VISIBILITY_FILE', target)
    app = FastAPI()
    app.include_router(catalog.router, prefix='/api')

    def request(method='GET', payload=None, path='/api/catalog/visibility'):
        async def run():
            messages = []
            async def receive():
                return {'type': 'http.request', 'body': json.dumps(payload).encode(), 'more_body': False}
            async def send(message):
                messages.append(message)
            await app({'type': 'http', 'asgi': {'version':'3.0'}, 'http_version':'1.1',
                       'method':method, 'scheme':'http', 'path':path,
                       'query_string':b'', 'root_path':'', 'headers':[(b'content-type',b'application/json')],
                       'server':('test',80), 'client':('test',1)}, receive, send)
            status = next(m['status'] for m in messages if m['type']=='http.response.start')
            body = b''.join(m.get('body',b'') for m in messages if m['type']=='http.response.body')
            return status, json.loads(body)
        return asyncio.run(run())
    return request, target


def test_missing_and_round_trip_replacement(api):
    request, target = api
    target.unlink()
    assert request()[0] == 500
    assert request('PUT', {'excluded_folders':[]})[0] == 500
    assert not target.exists()
    target.write_text('{}')  # Explicit empty configuration.
    assert request() == (200, {'excluded_folders':[]})
    payload = {'excluded_folders':[' y:/English//Disc/ ', r'Y:\Klanten\Nieuw', r'\\server\share\Dutch']}
    status, saved = request('PUT', payload)
    assert status == 200
    assert saved == {'excluded_folders':[r'y:\English\Disc', r'Y:\Klanten\Nieuw', r'\\server\share\Dutch']}
    assert request() == (200, saved)
    assert json.loads(target.read_text()) == saved
    assert request('PUT', {'excluded_folders':[]}) == (200, {'excluded_folders':[]})
    assert request() == (200, {'excluded_folders':[]})


def test_preserve_unrelated_fields_and_distinct_parents(api):
    request, target = api
    target.write_text(json.dumps({'excluded_folders':[], 'other':{'enabled':True}}))
    payload = {'excluded_folders':[r'Y:\English\Nieuw', r'Y:\Klanten\Nieuw', 'Y:\\']}
    assert request('PUT', payload) == (200, payload)
    assert json.loads(target.read_text())['other'] == {'enabled':True}


@pytest.mark.parametrize('paths', [
    [''], [' '], ['English'], ['Y:English'], [r'\English'], ['/English'],
    [r'Y:\Bad?Name'], [r'Y:\Bad:Name'], [r'Y:\CON'], [r'Y:\folder.'],
    [r'Y:\English\..\Dutch'], [r'\\?\Y:\English'], ['Y:\\bad\x00name'],
    [r'Y:\English', 'y:/ENGLISH/'], ['Y:\\', 'y:/'], [None], [123], None,
])
def test_invalid_input_does_not_write(api, paths):
    request, target = api
    before = '{"excluded_folders": [], "keep": 1}\n'
    target.write_text(before)
    status, _ = request('PUT', {'excluded_folders':paths})
    assert status == 422
    assert target.read_text() == before


@pytest.mark.parametrize('failure', ['dump', 'fsync', 'replace'])
@pytest.mark.parametrize('existing', [False,True])
def test_atomic_failures_preserve_previous_file(api, monkeypatch, failure, existing):
    request, target = api
    before = '{"excluded_folders": ["Y:\\\\Old"], "other": 7}\n'
    if existing:
        target.write_text(before)
    else:
        target.unlink()
    owner = catalog.json if failure == 'dump' else catalog.os
    monkeypatch.setattr(owner, failure, Mock(side_effect=OSError('Disk failure')))
    assert request('PUT', {'excluded_folders':[r'Y:\New']})[0] == 500
    assert (target.read_text() if target.exists() else None) == (before if existing else None)
    assert sorted(target.parent.iterdir()) == ([target] if existing else [])


@pytest.mark.parametrize('contents', ['invalid JSON', '[]', '{"excluded_folders":[""]}'])
def test_corrupt_configuration_is_not_overwritten(api, contents):
    request, target = api
    target.write_text(contents)
    assert request()[0] == 500
    assert request('PUT', {'excluded_folders':[r'Y:\English']})[0] == 500
    assert target.read_text() == contents
