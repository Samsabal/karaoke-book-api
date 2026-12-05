"""Spawn real independent writers; all database/configuration/lock paths are temporary."""
import json
import multiprocessing
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlmodel import SQLModel, Session, create_engine, select

from app.api import catalog, validation
from app.models.song import Song
from app.models.song_version import SongVersion
from app.services import corrections, sync_executor, writer_coordination as coordination


def _json_writer(kind, number, target, lock, started, entered, release, pause):
    coordination.WRITER_LOCK_PATH=Path(lock)
    started.set()
    if kind=='visibility':
        catalog.VISIBILITY_FILE=Path(target)
        read=catalog._load_settings
        def guarded_read():
            data=read()
            entered.set()
            if pause: assert release.wait(15)
            return data
        catalog._load_settings=guarded_read
        if number==1:
            catalog.put_catalog_visibility(catalog.CatalogVisibility(excluded_folders=[r'Y:\Hidden']))
        else:
            catalog.put_version_overrides(catalog.VersionOverrides(version_overrides={r'Y:\a.mp3':'include'}))
    else:
        corrections.CORRECTIONS_FILE=Path(target)
        read=corrections.load_corrections
        def guarded_read(path=None):
            data=read(path)
            entered.set()
            if pause: assert release.wait(15)
            return data
        corrections.load_corrections=guarded_read
        corrections.save_correction(fr'Y:\file{number}.mp3','Artist',f'Title {number}')


def _sql_writer(kind, db, xml, backup, lock, started, entered, release, pause):
    import os
    from app.services.sync_planner import plan_virtualdj_sync
    coordination.WRITER_LOCK_PATH=Path(lock)
    corrections.CORRECTIONS_FILE=Path(backup)
    os.environ['VIRTUALDJ_XML_PATH']=str(xml)
    engine=create_engine('sqlite:///'+str(db))
    started.set()
    with Session(engine) as session:
        if kind=='sync':
            def prepare(locked):
                plan=plan_virtualdj_sync(locked)
                entered.set()
                if pause: assert release.wait(15)
                return plan
            sync_executor.execute_virtualdj_sync(session,prepare_plan=prepare)
        elif kind=='metadata':
            read=validation.load_corrections
            def guarded_read(path=None):
                result=read(path)
                entered.set()
                if pause: assert release.wait(15)
                return result
            validation.load_corrections=guarded_read
            validation.edit_song_metadata(validation.BulkSongCorrection(
                filepaths=[r'Y:\old.mp3'],artist='Edited Artist',title='Edited Title'),session)
        else:
            read=validation._read_virtualdj_source
            def guarded_read():
                entered.set()
                if pause: assert release.wait(15)
                return read()
            validation._read_virtualdj_source=guarded_read
            if kind=='bulk':
                validation.resolve_songs(validation.BulkSongCorrection(
                    filepaths=[r'Y:\opaque.zip'],artist='Artist',title='Title'),session)
            else:
                validation.resolve_song(validation.SongCorrection(filepath=r'Y:\opaque.zip',artist='Artist',title='Title'),session)
    engine.dispose()


def finish(processes):
    for process in processes:
        process.join(20)
        assert not process.is_alive(), 'Writer did not finish'
        assert process.exitcode==0


def cleanup(processes):
    for process in processes:
        if process.is_alive(): process.terminate()
        process.join(5)


@pytest.mark.parametrize('kind',['visibility','corrections'])
def test_json_read_modify_write_is_serialized_across_processes(tmp_path,kind):
    target=tmp_path/'settings.json'
    original={'excluded_folders':[],'version_overrides':{},'unrelated':7} if kind=='visibility' else {
        'old':{'artist':'Old','title':'Song'}}
    target.write_text(json.dumps(original))
    ctx=multiprocessing.get_context('spawn')
    started1,started2,entered1,entered2,release=[ctx.Event() for _ in range(5)]
    lock=coordination.WRITER_LOCK_PATH
    first=ctx.Process(target=_json_writer,args=(kind,1,target,lock,started1,entered1,release,True))
    second=ctx.Process(target=_json_writer,args=(kind,2,target,lock,started2,entered2,release,False))
    processes=[first,second]
    first.start()
    try:
        assert entered1.wait(15)
        second.start()
        assert started2.wait(15)
        assert not entered2.wait(0.2)  # Cannot read an old JSON snapshot while the other writer holds it.
        release.set()
        finish(processes)
    finally:
        release.set()
        cleanup([p for p in processes if p.pid is not None])
    data=json.loads(target.read_text())
    if kind=='visibility':
        assert data=={'excluded_folders':[r'Y:\Hidden'],'version_overrides':{r'Y:\a.mp3':'include'},'unrelated':7}
    else:
        assert len(data)==3 and data['old']==original['old']
        assert data[r'Y:\file1.mp3']['title']=='Title 1'
        assert data[r'Y:\file2.mp3']['title']=='Title 2'


@pytest.fixture
def data(tmp_path,monkeypatch):
    db=tmp_path/'catalog.db'
    xml=tmp_path/'database.xml'
    xml.write_text('<VirtualDJ_Database><Song FilePath="Y:\\old.mp3"><Tags Author="Artist" Title="Title"/>'
                   '<Infos PlayCount="20"/></Song><Song FilePath="Y:\\opaque.zip"><Infos PlayCount="3"/>'
                   '</Song></VirtualDJ_Database>')
    monkeypatch.setenv('VIRTUALDJ_XML_PATH',str(xml))
    engine=create_engine('sqlite:///'+str(db))
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Song(id=1,artist='Artist',title='Title',normalized_artist='artist',normalized_title='title',play_count=10))
        session.add(SongVersion(song_id=1,filepath=r'Y:\old.mp3',filename='old.mp3',play_count=10,source='virtualdj'))
        session.commit()
    yield db,xml,engine
    engine.dispose()


@pytest.mark.parametrize('first_kind,second_kind',[
    ('sync','correction'),('correction','sync'),('sync','bulk'),('bulk','sync')])
def test_sync_and_corrections_cannot_lose_aggregate_updates(data,first_kind,second_kind):
    db,xml,engine=data
    backup=corrections.CORRECTIONS_FILE
    backup.write_text('{}')
    ctx=multiprocessing.get_context('spawn')
    started1,started2,entered1,entered2,release=[ctx.Event() for _ in range(5)]
    lock=coordination.WRITER_LOCK_PATH
    first=ctx.Process(target=_sql_writer,args=(first_kind,db,xml,backup,lock,started1,entered1,release,True))
    second=ctx.Process(target=_sql_writer,args=(second_kind,db,xml,backup,lock,started2,entered2,release,False))
    processes=[first,second]
    first.start()
    try:
        assert entered1.wait(15)
        second.start()
        assert started2.wait(15)
        assert not entered2.wait(0.2)
        release.set()
        finish(processes)
    finally:
        release.set()
        cleanup([p for p in processes if p.pid is not None])
    with Session(engine) as session:
        versions=session.exec(select(SongVersion)).all()
        song=session.get(Song,1)
        assert len(versions)==2
        assert sorted(v.play_count for v in versions)==[3,20]
        assert song.play_count==sum(v.play_count for v in versions)==23
        assert (song.artist,song.title)==('Artist','Title')
    assert json.loads(backup.read_text())=={r'Y:\opaque.zip':{'artist':'Artist','title':'Title'}}


@pytest.mark.parametrize('first_kind,second_kind',[('metadata','correction'),('correction','metadata')])
def test_metadata_and_single_correction_preserve_both_backups_and_version_totals(data,first_kind,second_kind):
    db,xml,engine=data
    backup=corrections.CORRECTIONS_FILE
    backup.write_text('{}')
    ctx=multiprocessing.get_context('spawn')
    started1,started2,entered1,entered2,release=[ctx.Event() for _ in range(5)]
    first=ctx.Process(target=_sql_writer,args=(first_kind,db,xml,backup,coordination.WRITER_LOCK_PATH,started1,entered1,release,True))
    second=ctx.Process(target=_sql_writer,args=(second_kind,db,xml,backup,coordination.WRITER_LOCK_PATH,started2,entered2,release,False))
    processes=[first,second]
    first.start()
    try:
        assert entered1.wait(15)
        second.start()
        assert started2.wait(15) and not entered2.wait(0.2)
        release.set()
        finish(processes)
    finally:
        release.set()
        cleanup([p for p in processes if p.pid is not None])
    with Session(engine) as session:
        versions=session.exec(select(SongVersion)).all()
        songs=session.exec(select(Song)).all()
        assert len(versions)==len(songs)==2
        assert sorted(song.play_count for song in songs)==[3,10]
        for song in songs:
            assert song.play_count==sum(v.play_count for v in versions if v.song_id==song.id)
        assert {(song.artist,song.title) for song in songs}=={('Artist','Title'),('Edited Artist','Edited Title')}
    assert json.loads(backup.read_text())=={
        r'Y:\old.mp3':{'artist':'Edited Artist','title':'Edited Title'},
        r'Y:\opaque.zip':{'artist':'Artist','title':'Title'}}


def test_single_resolution_recalculates_an_incorrect_stored_total(data):
    _,_,engine=data
    with engine.begin() as connection:
        connection.execute(Song.__table__.update().values(play_count=999))
    with Session(engine) as session:
        session.get(Song,1)  # A clean identity-map entry is refreshed after acquiring the write lock.
        result=validation.resolve_song(validation.SongCorrection(filepath=r'Y:\opaque.zip',artist='Artist',title='Title'),session)
        assert result['total_song_plays']==13
        assert session.get(Song,1).play_count==13


@pytest.mark.parametrize('operation',['single','bulk','metadata','sync'])
def test_sql_writers_require_gate_before_sqlite_transaction(data,operation):
    _,_,engine=data
    with Session(engine) as session:
        session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        with pytest.raises(ValueError,match='must own the SQLite transaction'):
            if operation=='sync': sync_executor.execute_virtualdj_sync(session)
            elif operation=='single':
                validation.resolve_song(validation.SongCorrection(filepath=r'Y:\opaque.zip',artist='A',title='T'),session)
            else:
                function=validation.resolve_songs if operation=='bulk' else validation.edit_song_metadata
                function(validation.BulkSongCorrection(filepaths=[r'Y:\opaque.zip'],artist='A',title='T'),session)
        session.rollback()


def test_failed_json_write_releases_gate_for_another_process(tmp_path,monkeypatch):
    target=tmp_path/'visibility.json'
    target.write_text('{"excluded_folders":[],"custom":7}')
    monkeypatch.setattr(catalog,'VISIBILITY_FILE',target)
    before=target.read_bytes()
    with monkeypatch.context() as patch:
        def fail(*args): raise OSError('Replacement failed')
        patch.setattr(catalog.os,'replace',fail)
        with pytest.raises(HTTPException):
            catalog.put_catalog_visibility(catalog.CatalogVisibility(excluded_folders=[r'Y:\Hidden']))
    assert target.read_bytes()==before
    ctx=multiprocessing.get_context('spawn')
    started,entered,release=[ctx.Event() for _ in range(3)]
    process=ctx.Process(target=_json_writer,args=('visibility',2,target,coordination.WRITER_LOCK_PATH,started,entered,release,False))
    process.start()
    try:
        assert entered.wait(15)
        finish([process])
    finally:
        cleanup([process])
    assert json.loads(target.read_text())['version_overrides']=={r'Y:\a.mp3':'include'}
