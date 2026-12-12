"""Public catalog API tests use temporary settings and in-memory SQLite only."""
import asyncio
import json
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine

from app.api import catalog
from app.db import get_session
from app.models.song import Song
from app.models.song_version import SongVersion


@pytest.fixture
def public_api(tmp_path, monkeypatch):
    target = tmp_path / 'catalog_visibility.json'
    monkeypatch.setattr(catalog, 'VISIBILITY_FILE', target)
    target.write_text(json.dumps({
        'excluded_folders':[r'Y:\Hidden'],
        'version_overrides':{r'Y:\Hidden\a.mp3':'include', r'Y:\Visible\q.mp3':'exclude'},
    }))
    engine = create_engine('sqlite://', connect_args={'check_same_thread':False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        for ident, artist, title in [(1,'ABBA','Dancing'),(2,'abba','Mamma'),(3,'Beatles','Help'),
                                     (4,'Queen','Song'),(5,'Zoo','Alpha'),(6,'zoo','Beta'),(7,'None','Orphan')]:
            session.add(Song(id=ident,artist=artist,title=title,play_count=100))
        for song_id, filepath in [(1,r'Y:\Hidden\a.mp3'),(2,r'Y:\Hidden\b.mp3'),
                                  (2,r'Y:\Visible\b.mp3'),(2,r'Y:\Visible\b2.mp3'),
                                  (3,r'Y:\Hidden\c.mp3'),(4,r'Y:\Visible\q.mp3'),
                                  (5,r'Y:\Visible\z.mp3'),(6,r'Y:\Visible\z2.mp3')]:
            session.add(SongVersion(song_id=song_id,filepath=filepath,filename=filepath,play_count=10))
        session.commit()
    # Reject all SQL writes during requests.
    def readonly(conn,cursor,statement,parameters,context,executemany):
        assert statement.lstrip().upper().startswith('SELECT'), statement
    event.listen(engine,'before_cursor_execute',readonly)
    app = FastAPI()
    app.include_router(catalog.router, prefix='/api')
    def sessions():
        with Session(engine) as session:
            yield session
    app.dependency_overrides[get_session] = sessions

    def request(query=''):
        async def run():
            messages=[]
            async def receive():
                return {'type':'http.request','body':b'','more_body':False}
            async def send(message):
                messages.append(message)
            url=urlsplit('/api/catalog/songs'+query)
            await app({'type':'http','asgi':{'version':'3.0'},'http_version':'1.1',
                       'method':'GET','scheme':'http','path':url.path,'query_string':url.query.encode(),
                       'root_path':'','headers':[],'server':('test',80),'client':('test',1)}, receive, send)
            return (next(m['status'] for m in messages if m['type']=='http.response.start'),
                    json.loads(b''.join(m.get('body',b'') for m in messages if m['type']=='http.response.body')))
        return asyncio.run(run())
    yield request,target
    engine.dispose()


def test_visible_songs_order_unique_and_public_fields(public_api):
    request,target=public_api
    before=target.read_bytes()
    status,data=request()
    assert status==200 and data['total']==4
    assert [song['id'] for song in data['songs']]==[1,2,5,6]
    assert all(set(song)=={'id','artist','title','language'} for song in data['songs'])
    assert 'Y:' not in json.dumps(data) and 'filepath' not in json.dumps(data)
    assert target.read_bytes()==before


@pytest.mark.parametrize('query,ids,total', [
    ('?search=aBbA',[1,2],2),('?search=mAMMa',[2],1),('?search=Help',[],0),
    ('?search=missing',[],0),('?search=%20%20',[1,2,5,6],4),
    ('?limit=2&offset=1',[2,5],4),('?limit=1&offset=2',[5],4),
    ('?search=ABBA&limit=1&offset=1',[2],2),('?offset=99',[],4),
])
def test_search_and_pagination_after_visibility(public_api,query,ids,total):
    status,data=public_api[0](query)
    assert status==200 and data['total']==total
    assert [song['id'] for song in data['songs']]==ids


def test_settings_loaded_once_per_request(public_api,monkeypatch):
    reader=Mock(wraps=catalog._load_settings)
    monkeypatch.setattr(catalog,'_load_settings',reader)
    assert public_api[0]()[0]==200
    reader.assert_called_once_with()


def test_missing_settings_and_pagination_bounds(public_api):
    request,target=public_api
    target.unlink()
    status,data=request('?limit=0&offset=-1')
    assert status==500 and 'songs' not in data
    assert not target.exists()
    target.write_text('{}')
    status,data=request('?limit=0&offset=-1')
    assert status==200 and data['limit']==1 and data['offset']==0 and data['total']==6
    assert request('?limit=999')[1]['limit']==500


@pytest.mark.parametrize('contents', ['bad JSON','[]','{"excluded_folders":["relative"]}',
                                    '{"version_overrides":{"Y:/a.mp3":"invalid"}}'])
def test_malformed_settings_fail_closed(public_api,contents):
    request,target=public_api
    target.write_text(contents)
    status,data=request()
    assert status==500
    assert data=={'detail':'Catalog visibility could not be evaluated'}
    assert target.read_text()==contents


def test_unreadable_settings_fail_closed(public_api,monkeypatch):
    monkeypatch.setattr(catalog,'_load_settings',Mock(side_effect=PermissionError('secret path')))
    status,data=public_api[0]()
    assert status==500 and 'secret' not in json.dumps(data)
