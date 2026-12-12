"""Visibility batches use temporary configuration and no database connections."""
import json
from unittest.mock import Mock

import pytest

from app.api import catalog
from app.services.catalog_visibility import CatalogVisibilityEvaluator


@pytest.fixture
def settings(tmp_path, monkeypatch):
    path = tmp_path / 'catalog_visibility.json'
    path.write_text('{}')
    monkeypatch.setattr(catalog, 'VISIBILITY_FILE', path)
    return path


def test_default_visibility_and_missing_config_stays_missing(settings):
    settings.unlink()
    with pytest.raises(ValueError, match='Restore a verified backup'):
        CatalogVisibilityEvaluator()
    assert not settings.exists()
    settings.write_text('{}')
    evaluator = CatalogVisibilityEvaluator()
    assert evaluator.is_version_visible(r'Y:\English\a.mp3')
    assert evaluator.is_song_visible([r'Y:\English\a.mp3'])
    assert not evaluator.is_song_visible([])
    assert settings.read_text() == '{}'


@pytest.mark.parametrize('path,visible', [
    (r'Y:\English\a.mp3', False), ('y:/ENGLISH/disc/a.mp3', False),
    (r'Y:\English2\a.mp3', True), (r'Y:\Other\English\a.mp3', True),
    (r'Z:\English\a.mp3', True), (r'Y:\Dutch\a.mp3', True),
])
def test_inheritance_nested_folders_and_boundaries(settings, path, visible):
    settings.write_text(json.dumps({'excluded_folders':['Y:/English/']}))
    assert CatalogVisibilityEvaluator().is_version_visible(path) is visible


def test_overrides_win_in_both_directions(settings):
    settings.write_text(json.dumps({
        'excluded_folders':[r'Y:\English', r'Y:\English\Nested'],
        'version_overrides':{r'Y:\English\Nested\a.mp3':'include', r'Y:\Dutch\b.mp3':'exclude'},
    }))
    evaluator = CatalogVisibilityEvaluator()
    assert evaluator.is_version_visible('y:/english/NESTED/A.MP3')
    assert not evaluator.is_version_visible(r'Y:\English\Nested\other.mp3')
    assert not evaluator.is_version_visible('y:/dutch/B.mp3')
    assert evaluator.is_version_visible(r'Y:\Dutch\b.mp3.copy')


def test_drive_root_and_unc_paths(settings):
    settings.write_text(json.dumps({'excluded_folders':['Y:\\', r'\\Server\Share\English']}))
    evaluator = CatalogVisibilityEvaluator()
    assert not evaluator.is_version_visible(r'Y:\deep\a.mp3')
    assert not evaluator.is_version_visible('//server/share/ENGLISH/a.mp3')
    assert evaluator.is_version_visible(r'\\server\share\English2\a.mp3')
    assert evaluator.is_version_visible(r'Z:\deep\a.mp3')


def test_song_with_mixed_versions_and_snapshot_read_once(settings, monkeypatch):
    settings.write_text(json.dumps({'excluded_folders':[r'Y:\Hidden'],
                                    'version_overrides':{r'Y:\Hidden\allowed.mp3':'include'}}))
    before = settings.read_bytes()
    reader = Mock(wraps=catalog._load_settings)
    monkeypatch.setattr(catalog, '_load_settings', reader)
    evaluator = CatalogVisibilityEvaluator()
    assert not evaluator.is_song_visible([r'Y:\Hidden\a.mp3', r'Y:\Hidden\b.mp3'])
    assert evaluator.is_song_visible([r'Y:\Hidden\a.mp3', r'Y:\Visible\a.mp3'])
    assert evaluator.is_song_visible([r'Y:\Hidden\a.mp3', r'Y:\Hidden\allowed.mp3'])
    assert settings.read_bytes() == before
    settings.write_text('{}')
    assert not evaluator.is_version_visible(r'Y:\Hidden\a.mp3')
    reader.assert_called_once_with()
    assert CatalogVisibilityEvaluator().is_version_visible(r'Y:\Hidden\a.mp3')


@pytest.mark.parametrize('contents', [
    'invalid JSON', '[]', '{"excluded_folders": ["relative"]}',
    json.dumps({'excluded_folders':[r'Y:\English','y:/ENGLISH/']}),
    json.dumps({'version_overrides':{r'Y:\a.mp3':'invalid'}}),
    json.dumps({'version_overrides':{r'Y:\a.mp3':'inherit'}}),
    json.dumps({'version_overrides':{r'Y:\a.mp3':'include','y:/A.MP3':'exclude'}}),
])
def test_malformed_configuration_is_not_ignored(settings, contents):
    settings.write_text(contents)
    with pytest.raises(ValueError):
        CatalogVisibilityEvaluator()
    assert settings.read_text() == contents


def test_unreadable_configuration_error_propagates(settings, monkeypatch):
    monkeypatch.setattr(catalog, '_load_settings', Mock(side_effect=PermissionError('Denied')))
    with pytest.raises(PermissionError):
        CatalogVisibilityEvaluator()
