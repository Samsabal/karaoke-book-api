"""Administrative visibility is opt-in and does not modify historical data."""
import json
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlmodel import SQLModel, Session, create_engine
from app.api import catalog, libary, validation
from app.models.song import Song
from app.models.song_version import SongVersion


@pytest.fixture
def admin(tmp_path,monkeypatch):
    target=tmp_path/'visibility.json'
    target.write_text(json.dumps({'excluded_folders':[r'Y:\Hidden'], 'version_overrides':{
        r'Y:\Hidden\a.zip':'include', r'Y:\Shown\d.zip':'exclude'}}))
    monkeypatch.setattr(catalog,'VISIBILITY_FILE',target)
    records=[{'filepath':path,'filename':name,'play_count':plays} for path,name,plays in [
        (r'Y:\Hidden\a.zip','opaque.zip',50),(r'Y:\Hidden\b.zip','opaque.zip',40),
        (r'Y:\Shown\c.zip','OPAQUE.ZIP',30),(r'Y:\Shown\d.zip','other.zip',20),
        (r'Y:\Shown\e.zip','other.zip',10),(r'Y:\Shown\f.zip','third.zip',5),
        (r'Y:\Shown\g.zip','third.zip',3),
    ]]
    monkeypatch.setattr(validation,'read_virtualdj_database',lambda _:records)
    engine=create_engine('sqlite://')
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        for ident,plays in [(1,100),(2,50),(3,20),(4,1)]:
            session.add(Song(id=ident,artist='Artist',title=f'Song {ident}',play_count=plays))
        for ident,path in [(1,r'Y:\Hidden\imported.mp3'),(2,r'Y:\Hidden\mixed.mp3'),
                           (2,r'Y:\Shown\mixed.mp3'),(3,r'Y:\Shown\visible.mp3')]:
            session.add(SongVersion(song_id=ident,filepath=path,filename='version.mp3',play_count=10))
        session.commit()
        yield session,target
    engine.dispose()


def test_library_filters_before_pagination_and_preserves_counts(admin):
    session,_=admin
    assert [s.id for s in libary.get_songs(session=session)]==[1,2,3,4]
    result=libary.get_songs(session=session,hide_excluded=True,include_total=True,limit=1,offset=1)
    assert result.total==2 and [s.id for s in result.songs]==[3]
    assert result.songs[0].play_count==20
    assert libary.get_songs(session=session,hide_excluded=True,search='Song 1',include_total=True).total==0
    assert len(libary.get_song_versions(2,session))==2  # Editing retains hidden versions.
    assert [s.play_count for s in libary.get_songs(session=session)]==[100,50,20,1]


def test_unresolved_and_groups_filter_before_pagination(admin):
    session,_=admin
    assert validation.get_unresolved_songs(session=session)['total']==7
    page=validation.get_unresolved_songs(session=session,hide_excluded=True,limit=1,offset=1)
    assert page['total']==5 and page['songs'][0]['play_count']==30
    groups=validation.get_unresolved_duplicate_groups(session=session,hide_excluded=True,limit=1,offset=1)
    assert groups['total']==2
    assert groups['groups'][0]['combined_plays']==8
    assert validation.get_unresolved_duplicate_groups(session=session)['total']==3
    preview=validation.get_unresolved_duplicates(r'Y:\Hidden\a.zip',session,hide_excluded=True)
    assert len(preview['songs'])==1 and preview['total_matching_plays']==30


@pytest.mark.parametrize('endpoint',[libary.get_songs,validation.get_unresolved_songs,validation.get_unresolved_duplicate_groups])
def test_once_per_request_and_invalid_settings_fail_closed(admin,monkeypatch,endpoint):
    session,target=admin
    reader=Mock(wraps=catalog._load_settings)
    monkeypatch.setattr(catalog,'_load_settings',reader)
    endpoint(session=session,hide_excluded=True)
    reader.assert_called_once_with()
    target.write_text('bad JSON')
    with pytest.raises(HTTPException) as error:
        endpoint(session=session,hide_excluded=True)
    assert error.value.status_code==500
    endpoint(session=session)  # Toggle off retains administrative access.
    assert target.read_text()=='bad JSON'
