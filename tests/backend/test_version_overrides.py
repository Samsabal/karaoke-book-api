"""Version visibility API regressions; reuse the temporary-config ASGI fixture."""
import json
from unittest.mock import Mock

import pytest
from test_catalog_visibility import api
from app.api import catalog

URL = '/api/catalog/visibility/versions'


def test_missing_round_trip_and_case_insensitive_updates(api):
    request, target = api
    target.unlink()
    assert request(path=URL)[0] == 500
    assert request('PUT', {'version_overrides': {}}, URL)[0] == 500
    assert not target.exists()
    target.write_text('{}')
    assert request(path=URL) == (200, {'version_overrides': {}})
    payload = {'version_overrides': {' y:/English//Track.MPG ': 'include', r'Y:\Dutch\Other.zip': 'exclude'}}
    expected = {'version_overrides': {r'y:\English\Track.MPG': 'include', r'Y:\Dutch\Other.zip': 'exclude'}}
    assert request('PUT', payload, URL) == (200, expected)
    assert request(path=URL) == (200, expected)
    assert json.loads(target.read_text()) == expected
    status, result = request('PUT', {'version_overrides': {'Y:/ENGLISH/TRACK.mpg': 'exclude'}}, URL)
    assert status == 200
    assert result['version_overrides'] == {r'y:\English\Track.MPG': 'exclude', r'Y:\Dutch\Other.zip': 'exclude'}


def test_inherit_removes_only_matching_path(api):
    request, target = api
    request('PUT', {'version_overrides': {r'Y:\a.mp3': 'include', r'Y:\other\a.mp3': 'exclude'}}, URL)
    expected = {'version_overrides': {r'Y:\other\a.mp3': 'exclude'}}
    assert request('PUT', {'version_overrides': {'y:/A.MP3': 'inherit', r'Y:\missing.mp3':'inherit'}}, URL) == (200, expected)
    assert request(path=URL) == (200, expected)
    assert 'inherit' not in target.read_text()
    assert request('PUT', {'version_overrides': {}}, URL) == (200, expected)


def test_folder_updates_and_version_updates_preserve_other_settings(api):
    request, target = api
    data = {'excluded_folders':[r'Y:\English'], 'version_overrides':{r'Y:\English\a.mp3':'include'},
            'custom':{'enabled':True}}
    target.write_text(json.dumps(data))
    assert request('PUT', {'excluded_folders':[r'Y:\Dutch']})[0] == 200
    after = json.loads(target.read_text())
    assert after['version_overrides'] == data['version_overrides']
    assert after['custom'] == data['custom']
    assert request('PUT', {'version_overrides':{r'Y:\Dutch\b.mp3':'exclude'}}, URL)[0] == 200
    after = json.loads(target.read_text())
    assert after['excluded_folders'] == [r'Y:\Dutch']
    assert after['custom'] == data['custom']
    assert len(after['version_overrides']) == 2


@pytest.mark.parametrize('overrides', [
    {'':'include'}, {' ':'exclude'}, {'relative.mp3':'include'}, {'Y:a.mp3':'exclude'},
    {'Y:\\':'include'}, {'Y:/folder/':'exclude'}, {r'\\server\share':'include'},
    {r'Y:\bad?.mp3':'include'}, {r'Y:\a.mp3':'unknown'}, {r'Y:\a.mp3':None},
    {r'Y:\a.mp3':True}, {r'Y:\a.mp3':'include','y:/A.MP3':'exclude'}, [], None,
])
def test_invalid_overrides_leave_settings_unchanged(api, overrides):
    request, target = api
    before = '{"excluded_folders": [], "custom": 7}\n'
    target.write_text(before)
    assert request('PUT', {'version_overrides':overrides}, URL)[0] == 422
    assert target.read_text() == before


@pytest.mark.parametrize('failure', ['dump','fsync','replace'])
@pytest.mark.parametrize('existing', [False,True])
def test_failed_writes_preserve_previous_settings(api, monkeypatch, failure, existing):
    request, target = api
    before = json.dumps({'excluded_folders':[r'Y:\Dutch'], 'version_overrides':{r'Y:\a.mp3':'include'}, 'custom':7})
    if existing:
        target.write_text(before)
    else:
        target.unlink()
    owner = catalog.json if failure == 'dump' else catalog.os
    monkeypatch.setattr(owner, failure, Mock(side_effect=OSError('Disk failure')))
    assert request('PUT', {'version_overrides':{r'Y:\a.mp3':'inherit', r'Y:\b.mp3':'exclude'}}, URL)[0] == 500
    assert (target.read_text() if target.exists() else None) == (before if existing else None)
    assert sorted(target.parent.iterdir()) == ([target] if existing else [])


def test_corrupt_saved_overrides_are_not_overwritten(api):
    request, target = api
    before = json.dumps({'version_overrides':{r'Y:\a.mp3':'invalid'}})
    target.write_text(before)
    assert request(path=URL)[0] == 500
    assert request('PUT', {'excluded_folders':[]})[0] == 500
    assert request('PUT', {'version_overrides':{}}, URL)[0] == 500
    assert target.read_text() == before
