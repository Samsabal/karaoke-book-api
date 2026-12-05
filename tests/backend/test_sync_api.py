"""Preview API exercises real planner inputs and SELECT-only temporary SQLite."""
import asyncio
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi import FastAPI
from sqlalchemy import event, update
from sqlmodel import SQLModel, Session, create_engine, select

from app.api import sync
from app.db import get_session
from app.models.song import Song
from app.models.song_version import SongVersion
from app.services import corrections
from app.services import sync_executor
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
    execution_app=FastAPI()
    execution_app.include_router(sync.router,prefix='/api')
    def writable_sessions():
        with Session(writable) as session:
            yield session
    execution_app.dependency_overrides[get_session]=writable_sessions
    def request(method='GET',path='/api/sync/preview',payload=None):
        async def run():
            messages=[]
            async def receive():
                return {'type':'http.request','body':json.dumps(payload).encode(),'more_body':False}
            async def send(message):
                messages.append(message)
            target_app=app if method=='GET' else execution_app
            await target_app({'type':'http','asgi':{'version':'3.0'},'http_version':'1.1','method':method,
                       'path':path,'query_string':b'','root_path':'','scheme':'http','headers':[(b'content-type',b'application/json')],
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
    def changed(session, **kwargs):
        plan=original(session, **kwargs)
        if change=='xml': xml.write_bytes(xml.read_bytes()+b'\n')
        elif change=='corrections': corrections.save_correction(r'Y:\opaque.zip','Other','Title')
        else:
            with engine.begin() as connection:
                connection.execute(update(Song).where(Song.id==1).values(title='Changed'))
        return plan
    monkeypatch.setattr(sync,'plan_virtualdj_sync',changed)
    status,data=request()
    assert status==409 and 'fresh preview' in data['detail']


def test_execution_requires_body_and_invalid_corrections_fail_closed(api):
    request,*_=api
    assert request('POST')[0]==405
    assert request('POST','/api/sync/execute')[0]==422
    corrections.CORRECTIONS_FILE.write_text('broken JSON')
    status,data=request()
    assert status==500 and 'Could not preview synchronization' in data['detail']


def database_state(engine):
    with Session(engine) as session:
        return ([v.model_dump() for v in session.exec(select(SongVersion).order_by(SongVersion.id)).all()],
                [s.model_dump() for s in session.exec(select(Song).order_by(Song.id)).all()])


def execute(request,preview_id):
    return request('POST','/api/sync/execute',{'preview_id':preview_id})


@pytest.mark.parametrize('payload',[{}, {'preview_id':''}, {'preview_id':123},
                                    {'preview_id':'invalid'}, {'preview_id':'a'*64,'extra':True}])
def test_invalid_execution_requests_do_not_write(api,payload):
    request,_,_,engine,_=api
    before=database_state(engine)
    assert request('POST','/api/sync/execute',payload)[0]==422
    assert database_state(engine)==before


def test_success_execution_results_noop_and_idempotence(api):
    request,xml,_,engine,_=api
    before_xml=xml.read_bytes()
    before_json=corrections.CORRECTIONS_FILE.read_bytes()
    preview=request()[1]
    status,data=execute(request,preview['preview_id'])
    assert status==200
    assert data['applied']=={'updated_versions':1,'affected_songs':3,'total_play_increase':2,
                             'created_songs':2,'imported_versions':2,'added_plays':11}
    assert data['play_totals']=={'existing_version_increase':2,'imported_plays':11,
                                 'total_added_plays':13,'decreased_plays_skipped':3}
    assert data['skipped']['decreased']==1 and data['skipped']['missing']==2
    assert data['skipped']['potential_moves']==1 and data['skipped']['resolvable_not_imported']==1
    committed=database_state(engine)
    assert execute(request,preview['preview_id'])[0]==409
    fresh=request()[1]
    status,data=execute(request,fresh['preview_id'])
    assert status==200 and all(value==0 for value in data['applied'].values())
    assert execute(request,fresh['preview_id'])[0]==200  # A repeat no-op remains a no-op.
    assert database_state(engine)==committed
    assert xml.read_bytes()==before_xml and corrections.CORRECTIONS_FILE.read_bytes()==before_json


@pytest.mark.parametrize('change',['xml','database','metadata','corrections','unknown_id'])
def test_stale_preview_rejected_without_writes(api,change):
    request,xml,_,engine,_=api
    preview_id=request()[1]['preview_id']
    if change=='xml': xml.write_bytes(xml.read_bytes()+b'\n')
    elif change=='corrections': corrections.save_correction(r'Y:\opaque.zip','Other','Title')
    elif change=='unknown_id': preview_id='0'*64
    else:
        with engine.begin() as connection:
            if change=='database':
                connection.execute(update(SongVersion).where(SongVersion.filepath==r'Y:\up.mp3').values(play_count=2))
            else:
                connection.execute(update(Song).where(Song.id==1).values(title='Changed'))
    before=database_state(engine)
    status,data=execute(request,preview_id)
    assert status==409 and 'fresh preview' in data['detail']
    assert database_state(engine)==before


def test_concurrent_requests_are_rejected_and_lock_is_released(api,monkeypatch):
    request,*_=api
    preview_id=request()[1]['preview_id']
    started,release=Event(),Event()
    real_executor=sync.execute_virtualdj_sync
    def paused(*args,**kwargs):
        started.set()
        assert release.wait(10)
        return real_executor(*args,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(sync,'execute_virtualdj_sync',paused)
        with ThreadPoolExecutor(max_workers=1) as pool:
            first=pool.submit(execute,request,preview_id)
            try:
                assert started.wait(10)
                status,data=execute(request,preview_id)
                assert status==409 and 'already running' in data['detail']
            finally:
                release.set()
            assert first.result(timeout=10)[0]==200
    assert execute(request,request()[1]['preview_id'])[0]==200


def test_database_writer_cannot_race_locked_preview_validation(api,monkeypatch):
    request,_,db,_,_=api
    preview_id=request()[1]['preview_id']
    real_executor=sync.execute_virtualdj_sync
    attempts=[]
    def guarded(session,*,prepare_plan):
        def verify(locked_session):
            plan=prepare_plan(locked_session)
            other=sqlite3.connect(str(db),timeout=0)
            try:
                with pytest.raises(sqlite3.OperationalError,match='locked'):
                    other.execute("UPDATE song SET title='Racing edit' WHERE id=1")
                attempts.append(True)
            finally:
                other.rollback()
                other.close()
            return plan
        return real_executor(session,prepare_plan=verify)
    monkeypatch.setattr(sync,'execute_virtualdj_sync',guarded)
    assert execute(request,preview_id)[0]==200 and attempts==[True]


@pytest.mark.parametrize('failure',['import','commit'])
def test_execution_failure_rolls_back_and_releases_lock(api,monkeypatch,failure):
    request,_,_,engine,_=api
    preview_id=request()[1]['preview_id']
    before=database_state(engine)
    with monkeypatch.context() as patch:
        if failure=='import':
            original=sync_executor.import_song
            def failing_import(*args,**kwargs):
                version=original(*args,**kwargs)
                args[0].flush()
                raise RuntimeError('Failure after partial inserts')
            patch.setattr(sync_executor,'import_song',failing_import)
        else:
            def failing_commit(*args,**kwargs): raise RuntimeError('Commit failed')
            patch.setattr(Session,'commit',failing_commit)
        status,data=execute(request,preview_id)
        assert status==500 and 'rolled back' in data['detail']
    assert database_state(engine)==before
    assert request()[1]['preview_id']==preview_id
    assert execute(request,preview_id)[0]==200
