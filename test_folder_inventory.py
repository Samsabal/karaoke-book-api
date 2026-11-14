"""Folder inventory checks use temporary XML and the real importer reader."""
import xml.etree.ElementTree as ET

import pytest
from fastapi import FastAPI

from app.api import validation


@pytest.fixture
def source(tmp_path, monkeypatch):
    path = tmp_path / 'database.xml'
    monkeypatch.setattr(validation, 'DATABASE_XML', path)

    def write(records):
        root = ET.Element('VirtualDJ_Database')
        for filepath, plays in records:
            song = ET.SubElement(root, 'Song')
            if filepath is not None:
                song.set('FilePath', filepath)
            infos = ET.SubElement(song, 'Infos')
            if plays is not None:
                infos.set('PlayCount', str(plays))
        ET.ElementTree(root).write(path, encoding='utf-8')
    return write


def children(folder):
    return {child['name']: child for child in folder['children']}


def test_hierarchy_and_descendant_totals(source):
    source([(r'Y:\English\Disc\one.zip', 5), (r'Y:\English\two.mp3', 2),
            (r'Y:\Klanten\Harry\three.mpg', 8), (r'Y:\direct.mp3', 3)])
    root = validation.get_source_folders()
    assert root['name'] == 'Y:' and root['path'] == 'Y:\\'
    assert (root['played_files'], root['plays']) == (4, 18)
    english = children(root)['English']
    assert (english['played_files'], english['plays']) == (2, 7)
    disc = children(english)['Disc']
    assert disc['path'] == r'Y:\English\Disc'
    assert (disc['played_files'], disc['plays']) == (1, 5)
    assert children(children(root)['Klanten'])['Harry']['plays'] == 8


def test_windows_comparison_and_first_spelling(source):
    source([(r'Y:\English\Mixed Case\one.zip', 5),
            ('y:/english/mixed case/two.zip', 7), (r'Y:\ENGLISH\Other\three.zip', 1)])
    root = validation.get_source_folders()
    assert len(root['children']) == 1
    english = children(root)['English']
    assert english['path'] == r'Y:\English'
    mixed = children(english)['Mixed Case']
    assert mixed['path'] == r'Y:\English\Mixed Case'
    assert (mixed['played_files'], mixed['plays']) == (2, 12)
    assert english['plays'] == 13


def test_same_names_under_different_parents_stay_separate(source):
    source([(r'Y:\English\Nieuw\one.zip', 4),
            (r'Y:\Klanten\Nieuw\two.zip', 9), (r'Y:\Nieuw\three.zip', 2)])
    root = validation.get_source_folders()
    assert children(children(root)['English'])['Nieuw']['plays'] == 4
    assert children(children(root)['Klanten'])['Nieuw']['plays'] == 9
    assert children(root)['Nieuw']['plays'] == 2


def test_zero_play_folders_and_original_names(source):
    source([(r'Y:\Nieuwe Release\Geen plays\one.zip', 0),
            (r'Y:\Nederlands & Español\two.mpg', None),
            (r'Y:\Klanten\negative.zip', -1)])
    root = validation.get_source_folders()
    assert root['played_files'] == root['plays'] == 0
    assert children(children(root)['Nieuwe Release'])['Geen plays']['plays'] == 0
    assert children(root)['Nederlands & Español']['path'] == r'Y:\Nederlands & Español'


def test_empty_source_and_outside_root(source):
    source([])
    assert validation.get_source_folders()['children'] == []
    source([(None, 10), (r'Z:\Other\file.zip', 10), ('relative/file.zip', 10)])
    root = validation.get_source_folders()
    assert root['children'] == [] and root['plays'] == 0


def test_get_route_has_no_database_dependency():
    app = FastAPI()
    app.include_router(validation.router, prefix='/api')
    route = next(route for route in app.routes if route.path == '/api/validation/folders')
    assert 'GET' in route.methods
    assert route.dependant.dependencies == []
