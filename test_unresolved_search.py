"""Search uses real unresolved filtering and isolated in-memory SQLite."""
import pytest
from fastapi import FastAPI
from sqlmodel import SQLModel, Session, create_engine

from app.api import validation
from app.models.song_version import SongVersion


@pytest.fixture
def unresolved(monkeypatch):
    records = [
        dict(filepath='a', filename='opaque.zip', artist='Lee Towers', title=None, play_count=15),
        dict(filepath='b', filename='LEE clip.zip', artist=None, title=None, play_count=30),
        dict(filepath='c', filename='other.zip', artist=None, title='Never Walk Alone', play_count=20),
        dict(filepath='d', filename=None, artist=None, title=None, play_count=5),
        dict(filepath='imported', filename='Lee.zip', play_count=90),
        dict(filepath='zero', filename='Lee.zip', play_count=0),
        dict(filepath='resolved', filename='Lee.zip', artist='Lee', title='Title', play_count=80),
        dict(filepath='parsed', filename='Lee Towers - Song.mp3', play_count=70),
    ]
    monkeypatch.setattr(validation, 'read_virtualdj_database', lambda _: records)
    engine = create_engine('sqlite://')
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(SongVersion(song_id=1, filepath='imported', filename='Lee.zip'))
        session.commit()
        yield session
    engine.dispose()


@pytest.mark.parametrize('search,paths', [
    ('lEe', ['b', 'a']), ('TOWERS', ['a']), ('walk ALONE', ['c']),
    ('CLIP', ['b']), ('missing', []), ('Y:/', []),
])
def test_search_fields_and_case(unresolved, search, paths):
    result = validation.get_unresolved_songs(session=unresolved, search=search)
    assert result['total'] == len(paths)
    assert [s['filepath'] for s in result['songs']] == paths


def test_search_before_pagination(unresolved):
    result = validation.get_unresolved_songs(session=unresolved, search='lee', limit=1, offset=1)
    assert result['total'] == 2
    assert result['limit'] == 1 and result['offset'] == 1
    assert [s['filepath'] for s in result['songs']] == ['a']
    result = validation.get_unresolved_songs(session=unresolved, search='lee', offset=2)
    assert result['total'] == 2 and result['songs'] == []


@pytest.mark.parametrize('search', [None, '', '   '])
def test_empty_search_preserves_behavior(unresolved, search):
    result = validation.get_unresolved_songs(session=unresolved, search=search)
    assert result['total'] == 4
    assert [s['filepath'] for s in result['songs']] == ['b', 'c', 'a', 'd']
    assert result == validation.get_unresolved_songs(session=unresolved)


def test_pagination_clamping(unresolved):
    result = validation.get_unresolved_songs(session=unresolved, limit=0, offset=-1)
    assert result['limit'] == 1 and result['offset'] == 0
    assert result['total'] == 4 and result['songs'][0]['filepath'] == 'b'
    assert validation.get_unresolved_songs(session=unresolved, limit=999)['limit'] == 500


def test_optional_query_schema():
    app = FastAPI()
    app.include_router(validation.router)
    params = app.openapi()['paths']['/validation/unresolved']['get']['parameters']
    search = next(p for p in params if p['name'] == 'search')
    assert search['in'] == 'query' and not search['required']
