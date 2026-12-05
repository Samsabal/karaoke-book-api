"""Executor tests use a temporary SQLite file, XML and correction settings."""
import xml.etree.ElementTree as ET
from unittest.mock import Mock

import pytest
from sqlalchemy import event, update
from sqlmodel import SQLModel, Session, create_engine, select

from app.models.song import Song
from app.models.song_version import SongVersion
from app.services import corrections, sync_executor as executor
from app.services.sync_planner import plan_virtualdj_sync
from app.services.virtualdj_source import VirtualDJSourceError


@pytest.fixture
def sync(tmp_path, monkeypatch):
    xml = tmp_path / 'database.xml'
    monkeypatch.setenv('VIRTUALDJ_XML_PATH', str(xml))
    records = [
        (r'Y:\up1.mp3',15), (r'Y:\up2.mp3',8), (r'Y:\decreased.mp3',4),
        (r'Y:\same.mp3',7), (r'Y:\up3.mp3',4),
        (r'Y:\source-amb.mp3',10), ('y:/SOURCE-AMB.mp3',11),
        (r'Y:\stored-amb.mp3',7), (r'Y:\new.mp3',20),
    ]
    def write(rows=None):
        root = ET.Element('VirtualDJ_Database')
        for path, plays in records if rows is None else rows:
            song = ET.SubElement(root,'Song',FilePath=path)
            ET.SubElement(song,'Infos',PlayCount=str(plays))
        ET.ElementTree(root).write(xml,encoding='utf-8')
    write()
    corrections.save_correction(r'Y:\new.mp3','Manual Artist','Manual Title')
    visibility = tmp_path / 'visibility.json'
    visibility.write_text('{"excluded_folders":["Y:\\\\"],"custom":7}')
    engine = create_engine('sqlite:///'+str(tmp_path/'karaoke.db'))
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Song(id=1,artist='Stored Artist',title='Title',play_count=999))
        session.add(Song(id=2,artist='Other Artist',title='Other Title',play_count=1))
        for ident,song_id,path,plays,source in [
            (1,1,r'Y:\up1.mp3',10,'virtualdj'),(2,1,r'Y:\up2.mp3',5,'virtualdj'),
            (3,1,r'Y:\decreased.mp3',20,'virtualdj'),(4,1,r'Y:\same.mp3',7,'virtualdj'),
            (5,1,r'Y:\missing.mp3',9,'virtualdj'),(6,1,r'Y:\other.mp3',100,'other'),
            (7,2,r'Y:\up3.mp3',1,'virtualdj'),(8,2,r'Y:\source-amb.mp3',8,'virtualdj'),
            (9,2,r'Y:\stored-amb.mp3',2,'virtualdj'),(10,2,'y:/STORED-AMB.mp3',3,'virtualdj')
        ]:
            session.add(SongVersion(id=ident,song_id=song_id,filepath=path,filename='original.mp3',
                                    play_count=plays,source=source,filesize=123,duration_seconds=45))
        session.commit()
        yield session,xml,write,visibility
    engine.dispose()


def snapshot(session):
    return ([v.model_dump() for v in session.exec(select(SongVersion).order_by(SongVersion.id)).all()],
            [s.model_dump() for s in session.exec(select(Song).order_by(Song.id)).all()])


def test_assign_counts_recalculate_all_versions_and_idempotence(sync):
    session,xml,_,visibility = sync
    before_versions,before_songs = snapshot(session)
    before_xml = xml.read_bytes()
    before_corrections = corrections.CORRECTIONS_FILE.read_bytes()
    before_visibility = visibility.read_bytes()
    assert executor.execute_virtualdj_sync(session) == {
        'updated_versions':3,'affected_songs':2,'total_play_increase':11}
    versions,songs = snapshot(session)
    assert [v['play_count'] for v in versions] == [15,8,20,7,9,100,4,8,2,3]
    assert [s['play_count'] for s in songs] == [159,17]
    for before,after in zip(before_versions+before_songs,versions+songs):
        assert {k:v for k,v in before.items() if k!='play_count'} == {k:v for k,v in after.items() if k!='play_count'}
    assert executor.execute_virtualdj_sync(session) == {
        'updated_versions':0,'affected_songs':0,'total_play_increase':0}
    assert snapshot(session) == (versions,songs)
    assert xml.read_bytes() == before_xml
    assert corrections.CORRECTIONS_FILE.read_bytes() == before_corrections
    assert visibility.read_bytes() == before_visibility


def test_precomputed_plan_and_normalized_case_paths(sync):
    session,_,write,_ = sync
    write([('y:/UP1.mp3',15)])
    plan = plan_virtualdj_sync(session)
    result = executor.execute_virtualdj_sync(session,plan)
    assert result == {'updated_versions':1,'affected_songs':1,'total_play_increase':5}
    assert session.get(SongVersion,1).filepath == r'Y:\up1.mp3'


@pytest.mark.parametrize('change',['source','count','duplicate_source','duplicate_stored','missing'])
def test_stale_plan_rejected_before_updates(sync,change):
    session,_,write,_ = sync
    plan = plan_virtualdj_sync(session)
    if change == 'source':
        write([(r'Y:\up1.mp3',30)])
    elif change == 'duplicate_source':
        write([(r'Y:\up1.mp3',15),('y:/UP1.mp3',15)])
    elif change == 'missing':
        write([(r'Y:\unrelated.mp3',1)])
    elif change == 'count':
        session.get(SongVersion,1).play_count = 11
        session.commit()
    else:
        session.add(SongVersion(song_id=1,filepath='y:/UP1.mp3',filename='duplicate',
                                source='virtualdj',play_count=10))
        session.commit()
    before = snapshot(session)
    with pytest.raises(executor.StaleSyncPlanError):
        executor.execute_virtualdj_sync(session,plan)
    assert snapshot(session) == before


@pytest.mark.parametrize('failure',['second_version','song_total','commit'])
def test_partial_writes_roll_back_entire_transaction(sync,monkeypatch,failure):
    session,_,_,_ = sync
    before = snapshot(session)
    def fail(conn,cursor,statement,parameters,context,executemany):
        if statement.startswith('UPDATE songversion'):
            fail.updates += 1
            if failure == 'second_version' and fail.updates == 2:
                raise RuntimeError('Second version update failed')
        if failure == 'song_total' and statement.startswith('UPDATE song SET'):
            raise RuntimeError('Song total failed')
    fail.updates = 0
    event.listen(session.bind,'before_cursor_execute',fail)
    if failure == 'commit':
        monkeypatch.setattr(session,'commit',Mock(side_effect=RuntimeError('Commit failed')))
    try:
        with pytest.raises(RuntimeError):
            executor.execute_virtualdj_sync(session)
    finally:
        event.remove(session.bind,'before_cursor_execute',fail)
    assert snapshot(session) == before


def test_source_change_after_planning_is_rejected(sync,monkeypatch):
    session,_,write,_ = sync
    real_planner = executor.plan_virtualdj_sync
    calls = []
    def stale(session):
        plan = real_planner(session)
        calls.append(plan)
        if len(calls) == 2:
            write([(r'Y:\up1.mp3',99)])
        return plan
    monkeypatch.setattr(executor,'plan_virtualdj_sync',stale)
    before = snapshot(session)
    with pytest.raises(executor.StaleSyncPlanError,match='XML source changed'):
        executor.execute_virtualdj_sync(session)
    assert snapshot(session) == before


def test_conditional_update_rejects_last_moment_change(sync,monkeypatch):
    session,_,_,_ = sync
    before = snapshot(session)
    execute = session.execute
    changed = False
    def race(statement,*args,**kwargs):
        nonlocal changed
        if getattr(statement,'is_update',False) and not changed:
            changed = True
            execute(update(SongVersion).where(SongVersion.id==1).values(play_count=14))
        return execute(statement,*args,**kwargs)
    monkeypatch.setattr(session,'execute',race)
    with pytest.raises(executor.StaleSyncPlanError,match='before its update'):
        executor.execute_virtualdj_sync(session)
    assert snapshot(session) == before


def test_reject_pending_changes_without_committing_or_rolling_them_back(sync):
    session,_,_,_ = sync
    session.get(Song,1).artist = 'Pending edit'
    with pytest.raises(ValueError,match='pending changes'):
        executor.execute_virtualdj_sync(session)
    assert session.get(Song,1).artist == 'Pending edit' and session.dirty
    session.rollback()


def test_invalid_xml_does_not_change_database(sync):
    session,xml,_,_ = sync
    before = snapshot(session)
    xml.write_text('<broken')
    with pytest.raises(VirtualDJSourceError):
        executor.execute_virtualdj_sync(session)
    assert snapshot(session) == before
