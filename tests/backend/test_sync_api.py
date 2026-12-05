"""Preview API exercises real planner inputs and SELECT-only temporary SQLite."""
import asyncio
import hashlib
import json
import sqlite3

import pytest
from fastapi import FastAPI
from sqlalchemy import event, update
from sqlmodel import SQLModel, Session, create_engine

from app.api import sync
from app.db import get_session
from app.models.song import Song
from app.models.song_version import SongVersion
from app.services import corrections
from test_sync_planner import source


@pytest.fixture
def api(source,tmp_path):
    xml,write=source
    write([
        {'filepath':r'Y:\up.mp3','plays':3}, {'filepath':r'Y:\down.mp3','plays':2},
        {'filepath':r'Y:\same.mp3','plays':4}, {'filepath':r'Y:\dup.mp3','plays':9},
        {'filepath':r'Y:\New\track.mp3','plays':8,'filesize':1000,'duration':90,'artist':'Move','title':'Track'},
        {'filepath':r'Y:\Artist - New.mp3','plays':6}, {'filepath':r'Y:\opaque.zip','plays':5},
        {'filepath':r'Y:\unknown.zip','plays':3},
    ])
    corrections.save_correction(r'Y:\opaque.zip','Manual Artist','Manual Title')
    db=tmp_path/'preview.db'
    writable=create_engine('sqlite:///'+str(db))
    SQLModel.metadata.create_all(writable)
    with Session(writable) as session:
        session.add(Song(id=1,artist='Stored Artist',title='Stored Title',play_count=28))
        for path,filename,plays in [(r'Y:\up.mp3','up.mp3',1),(r'Y:\down.mp3','down.mp3',5),
                                    (r'Y:\same.mp3','same.mp3',4),(r'Y:\missing.mp3','missing.mp3',7),
                                    (r'Y:\dup.mp3','dup.mp3',1),('y:/DUP.mp3','dup.mp3',2),
                                    (r'Y:\Old\track.mp3','track.mp3',8)]:
            session.add(SongVersion(song_id=1,filepath=path,filename=filename,play_count=plays,
                                    filesize=1000 if filename=='track.mp3' else None,
                                    duration_seconds=90 if filename=='track.mp3' else None,source='virtualdj'))
        session.commit()
    readonly=create_engine('sqlite://',creator=lambda:sqlite3.connect(
        f'file:{db.as_posix()}?mode=ro',uri=True,check_same_thread=False))
    statements=[]
    def select_only(conn,cursor,statement,parameters,context,executemany):
        statements.append(statement)
        assert statement.lstrip().upper().startswith('SELECT'),statement
    event.listen(readonly,'before_cursor_execute',select_only)
    app=FastAPI()
    app.include_router(sync.router,prefix='/api')
    def sessions():
        with Session(readonly) as session:
            yield session
    app.dependency_overrides[get_session]=sessions
    def request(method='GET',path='/api/sync/preview'):
        async def run():
            messages=[]
            async def receive():
                return {'type':'http.request','body':b'','more_body':False}
            async def send(message):
                messages.append(message)
            await app({'type':'http','asgi':{'version':'3.0'},'http_version':'1.1','method':method,
                       'path':path,'query_string':b'','root_path':'','scheme':'http','headers':[],
                       'server':('test',80),'client':('test',1)},receive,send)
            status=next(m['status'] for m in messages if m['type']=='http.response.start')
            body=b''.join(m.get('body',b'') for m in messages if m['type']=='http.response.body')
            return status,json.loads(body)
        return asyncio.run(run())
    yield request,xml,db,writable,statements
    readonly.dispose()
    writable.dispose()


def test_summary_move_candidates_differences_and_read_only(api):
    request,xml,db,_,statements=api
    before=[p.read_bytes() for p in (xml,db,corrections.CORRECTIONS_FILE)]
    status,data=request()
    assert status==200
    assert data['summary']=={'unchanged':1,'increased':1,'decreased':1,'missing':2,
                            'new_resolvable':3,'unresolved':1,'ambiguous_paths':1,
                            'ambiguous_versions':2,'ambiguous_xml_records':1,
                            'potential_moves':1,'ambiguous_moves':0,
                            'total_play_increase':2,'total_play_decrease':3}
    assert data['plan']['increased'][0]['difference']==2
    assert data['plan']['decreased'][0]['difference']==-3
    assert data['plan']['potential_moves'][0]['status']=='candidate'
    assert data['source_snapshot']['sha256']==hashlib.sha256(xml.read_bytes()).hexdigest()
    assert data['source_snapshot']['size_bytes']==len(xml.read_bytes())
    assert data['source_snapshot']['path']==str(xml)
    assert len(data['preview_id'])==64
    assert request()[1]['preview_id']==data['preview_id']
    assert statements and [p.read_bytes() for p in (xml,db,corrections.CORRECTIONS_FILE)]==before


@pytest.mark.parametrize('change',['xml','database','metadata','corrections'])
def test_preview_id_tracks_relevant_input_changes(api,change):
    request,xml,_,engine,_=api
    before=request()[1]['preview_id']
    if change=='xml':
        xml.write_bytes(xml.read_bytes()+b'\n')
    elif change=='corrections':
        corrections.save_correction(r'Y:\opaque.zip','Changed Artist','Title')
    else:
        with engine.begin() as connection:
            if change=='database':
                connection.execute(update(SongVersion).where(SongVersion.filepath==r'Y:\up.mp3').values(play_count=2))
            else:
                connection.execute(update(Song).where(Song.id==1).values(artist='Changed Artist'))
    assert request()[1]['preview_id']!=before


@pytest.mark.parametrize('failure',['missing','unreadable','invalid','empty'])
def test_source_errors_are_clear(api,monkeypatch,failure):
    request,xml,_,_,_=api
    if failure=='missing': xml.unlink()
    elif failure=='invalid': xml.write_text('<broken')
    elif failure=='empty': xml.write_text('<VirtualDJ_Database/>')
    else:
        from app.services import sync_planner
        def denied(*args,**kwargs): raise PermissionError('Access denied')
        monkeypatch.setattr(sync_planner.ET,'fromstring',denied)
    status,data=request()
    assert status==500 and 'Could not preview synchronization' in data['detail']
    assert str(xml) in data['detail']


@pytest.mark.parametrize('change',['xml','corrections','database'])
def test_input_change_during_preview_is_rejected(api,monkeypatch,change):
    request,xml,_,engine,_=api
    original=sync.plan_virtualdj_sync
    def changed(session):
        plan=original(session)
        if change=='xml': xml.write_bytes(xml.read_bytes()+b'\n')
        elif change=='corrections': corrections.save_correction(r'Y:\opaque.zip','Other','Title')
        else:
            with engine.begin() as connection:
                connection.execute(update(Song).where(Song.id==1).values(title='Changed'))
        return plan
    monkeypatch.setattr(sync,'plan_virtualdj_sync',changed)
    status,data=request()
    assert status==409 and 'fresh preview' in data['detail']


def test_no_execution_route_and_invalid_corrections_fail_closed(api):
    request,*_=api
    assert request('POST')[0]==405
    assert request('POST','/api/sync/execute')[0]==404
    corrections.CORRECTIONS_FILE.write_text('broken JSON')
    status,data=request()
    assert status==500 and 'Could not preview synchronization' in data['detail']
