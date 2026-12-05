"""Duplicate groups use existing validation without accessing live data."""
import pytest
from sqlmodel import SQLModel, Session, create_engine
from app.api.validation import get_unresolved_duplicate_groups
from app.models.song_version import SongVersion


@pytest.fixture
def session(monkeypatch):
    records = [
        dict(filepath=str(i), filename=name, play_count=plays)
        for i, (name, plays) in enumerate([
            ('opaque.zip', 10), ('OPAQUE.ZIP', 20), ('opaque.mp3', 90),
            ('other.zip', 40), ('OTHER.ZIP', 5), ('alone.zip', 1),
            ('opaque.zip', 0), ('opaque.zip', 100), (None, 10), (None, 20),
        ])
    ]
    records.append(dict(filepath='tagged',filename='opaque.zip',play_count=200,artist='A',title='T'))
    records.append(dict(filepath='parsed',filename='Artist - Title.mp3',play_count=100))
    monkeypatch.setattr('app.api.validation.read_virtualdj_database', lambda _: records)
    engine = create_engine('sqlite://')
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(SongVersion(song_id=1,filepath='7',filename='opaque.zip',play_count=100))
        session.commit()
        yield session
    engine.dispose()


def test_grouping_order_and_unresolved_filter(session):
    result = get_unresolved_duplicate_groups(session=session)
    assert result['total'] == 2
    assert [(g['filename'].casefold(),g['version_count'],g['combined_plays']) for g in result['groups']] == [
        ('other.zip',2,45), ('opaque.zip',2,30),
    ]
    assert result['groups'][0]['song']['filepath'] == '3'
    assert result['groups'][0]['song']['play_count'] == 40


def test_pagination_and_filtered_total(session):
    result = get_unresolved_duplicate_groups(limit=1,offset=1,session=session)
    assert result['total'] == 2 and len(result['groups']) == 1
    assert result['groups'][0]['combined_plays'] == 30
    assert get_unresolved_duplicate_groups(offset=2,session=session)['groups'] == []
    assert get_unresolved_duplicate_groups(limit=999,offset=-1,session=session)['limit'] == 500
    assert get_unresolved_duplicate_groups(limit=0,session=session)['limit'] == 1


def test_empty_groups(session,monkeypatch):
    monkeypatch.setattr('app.api.validation.read_virtualdj_database', lambda _: [])
    result = get_unresolved_duplicate_groups(session=session)
    assert result['total'] == 0 and result['groups'] == []
