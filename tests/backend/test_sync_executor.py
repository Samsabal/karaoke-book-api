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
    corrections.save_correction(r'Y:\ignored.mp3','Manual Artist','Manual Title')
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
        'updated_versions':3,'affected_songs':2,'total_play_increase':11,
        'created_songs':0,'imported_versions':0,'added_plays':0}
    versions,songs = snapshot(session)
    assert [v['play_count'] for v in versions] == [15,8,20,7,9,100,4,8,2,3]
    assert [s['play_count'] for s in songs] == [159,17]
    for before,after in zip(before_versions+before_songs,versions+songs):
        assert {k:v for k,v in before.items() if k!='play_count'} == {k:v for k,v in after.items() if k!='play_count'}
    assert executor.execute_virtualdj_sync(session) == {
        'updated_versions':0,'affected_songs':0,'total_play_increase':0,
        'created_songs':0,'imported_versions':0,'added_plays':0}
    assert snapshot(session) == (versions,songs)
    assert xml.read_bytes() == before_xml
    assert corrections.CORRECTIONS_FILE.read_bytes() == before_corrections
    assert visibility.read_bytes() == before_visibility


def test_precomputed_plan_and_normalized_case_paths(sync):
    session,_,write,_ = sync
    write([('y:/UP1.mp3',15)])
    plan = plan_virtualdj_sync(session)
    result = executor.execute_virtualdj_sync(session,plan)
    assert result == {'updated_versions':1,'affected_songs':1,'total_play_increase':5,
                      'created_songs':0,'imported_versions':0,'added_plays':0}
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
    def stale(session, **kwargs):
        plan = real_planner(session, **kwargs)
        calls.append(plan)
        if len(calls) == 2:
            write([(r'Y:\up1.mp3',99)])
        return plan
    monkeypatch.setattr(executor,'plan_virtualdj_sync',stale)
    before = snapshot(session)
    with pytest.raises(executor.StaleSyncPlanError,match='XML source changed'):
        executor.execute_virtualdj_sync(session)
    assert snapshot(session) == before


@pytest.mark.parametrize('change', ['whitespace', 'replacement'])
def test_exact_snapshot_required_even_when_planned_counts_match(sync, change):
    session,xml,_,_ = sync
    plan = plan_virtualdj_sync(session)
    before = snapshot(session)
    if change == 'whitespace':
        xml.write_bytes(xml.read_bytes() + b'\n')
    else:
        replacement = xml.with_suffix('.next')
        replacement.write_bytes(xml.read_bytes())
        replacement.replace(xml)
    with pytest.raises(executor.StaleSyncPlanError, match='snapshot changed'):
        executor.execute_virtualdj_sync(session, plan)
    assert snapshot(session) == before


def test_source_replacement_after_updates_rolls_back(sync, monkeypatch):
    session,xml,_,_ = sync
    before = snapshot(session)
    original = session.execute
    changed = False
    def replace_after_update(statement, *args, **kwargs):
        nonlocal changed
        result = original(statement, *args, **kwargs)
        if getattr(statement, 'is_update', False) and not changed:
            changed = True
            replacement = xml.with_suffix('.next')
            replacement.write_bytes(xml.read_bytes())
            replacement.replace(xml)
        return result
    monkeypatch.setattr(session, 'execute', replace_after_update)
    with pytest.raises(executor.StaleSyncPlanError, match='XML source changed before commit'):
        executor.execute_virtualdj_sync(session)
    monkeypatch.setattr(session, 'execute', original)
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


def test_imports_reuse_songs_manual_corrections_and_are_idempotent(sync):
    session,xml,write,visibility = sync
    corrections.save_correction(r'Y:\new.mp3','New Artist','New Title')
    corrections.save_correction(r'Y:\extra.zip','New Artist','New Title')
    write([(r'Y:\up1.mp3',15), (r'Y:\stored artist - title.mp3',6),
           (r'Y:\new.mp3',20), (r'Y:\extra.zip',4), (r'Y:\unknown.zip',1)])
    before_xml, before_json, before_visibility = xml.read_bytes(),corrections.CORRECTIONS_FILE.read_bytes(),visibility.read_bytes()
    before_metadata = session.get(Song,1).model_dump()
    result = executor.execute_virtualdj_sync(session)
    assert result == {'updated_versions':1,'affected_songs':2,'total_play_increase':5,
                      'created_songs':1,'imported_versions':3,'added_plays':30}
    versions = session.exec(select(SongVersion)).all()
    assert len(versions) == 13
    imported = {v.filepath:v for v in versions if v.id>10}
    assert imported[r'Y:\stored artist - title.mp3'].song_id == 1
    assert imported[r'Y:\new.mp3'].song_id == imported[r'Y:\extra.zip'].song_id
    assert imported[r'Y:\new.mp3'].play_count == 20
    new_song = session.get(Song,imported[r'Y:\new.mp3'].song_id)
    assert (new_song.artist,new_song.title,new_song.play_count) == ('New Artist','New Title',24)
    assert session.get(Song,1).play_count == 162
    after_metadata = session.get(Song,1).model_dump()
    assert {k:v for k,v in before_metadata.items() if k!='play_count'} == {k:v for k,v in after_metadata.items() if k!='play_count'}
    assert not any(v.filepath==r'Y:\unknown.zip' for v in versions)
    before = snapshot(session)
    assert executor.execute_virtualdj_sync(session) == {
        'updated_versions':0,'affected_songs':0,'total_play_increase':0,
        'created_songs':0,'imported_versions':0,'added_plays':0}
    assert snapshot(session) == before
    assert xml.read_bytes()==before_xml and corrections.CORRECTIONS_FILE.read_bytes()==before_json
    assert visibility.read_bytes()==before_visibility


def test_import_duplicate_path_of_other_source_is_skipped(sync):
    session,_,write,_ = sync
    corrections.save_correction('y:/OTHER.mp3','New Artist','New Title')
    write([('y:/OTHER.mp3',200)])
    before = snapshot(session)
    result = executor.execute_virtualdj_sync(session)
    assert result['imported_versions']==result['created_songs']==result['added_plays']==0
    assert snapshot(session) == before


@pytest.mark.parametrize('change',['source_count','correction','new_version','ambiguous_source'])
def test_stale_imports_rejected_before_writing(sync,change):
    session,_,write,_ = sync
    corrections.save_correction(r'Y:\new.mp3','New Artist','New Title')
    plan = plan_virtualdj_sync(session)
    if change == 'source_count':
        write([(r'Y:\new.mp3',21)])
    elif change == 'correction':
        corrections.save_correction(r'Y:\new.mp3','Changed Artist','Changed Title')
    elif change == 'ambiguous_source':
        write([(r'Y:\new.mp3',20),('y:/NEW.mp3',20)])
    else:
        session.add(SongVersion(song_id=1,filepath='y:/NEW.mp3',filename='new',play_count=20,source='virtualdj'))
        session.commit()
    before = snapshot(session)
    with pytest.raises(executor.StaleSyncPlanError):
        executor.execute_virtualdj_sync(session,plan)
    assert snapshot(session) == before


@pytest.mark.parametrize('failure',['import','commit'])
def test_import_failure_rolls_back_new_songs_versions_and_count_updates(sync,monkeypatch,failure):
    session,_,_,_ = sync
    corrections.save_correction(r'Y:\new.mp3','New Artist','New Title')
    before = snapshot(session)
    real_import = executor.import_song
    def fail_after_import(*args,**kwargs):
        version = real_import(*args,**kwargs)
        session.flush()
        raise RuntimeError('Import failed after inserting version')
    if failure=='import':
        monkeypatch.setattr(executor,'import_song',fail_after_import)
    else:
        monkeypatch.setattr(session,'commit',Mock(side_effect=RuntimeError('Commit failed')))
    with pytest.raises(RuntimeError):
        executor.execute_virtualdj_sync(session)
    assert snapshot(session) == before


def test_ambiguous_logical_song_match_is_rejected(sync):
    session,_,_,_ = sync
    corrections.save_correction(r'Y:\new.mp3','New Artist','New Title')
    for _ in range(2):
        session.add(Song(artist='New Artist',title='New Title'))
    session.commit()
    before = snapshot(session)
    with pytest.raises(executor.StaleSyncPlanError,match='multiple existing logical Songs'):
        executor.execute_virtualdj_sync(session)
    assert snapshot(session) == before


@pytest.mark.parametrize('ambiguous',[False,True])
def test_move_candidates_are_never_imported_or_relinked(sync,ambiguous):
    session,xml,write,visibility=sync
    old=session.get(SongVersion,5)
    old.filename='Artist - Track.mp3'
    session.commit()
    rows=[(r'Y:\up1.mp3',15),(r'Y:\New\Artist - Track.mp3',30)]
    if ambiguous:
        rows.append((r'Y:\Other\Artist - Track.mp3',40))
    write(rows)
    corrections.save_correction(r'Y:\New\Artist - Track.mp3','Manual Artist','Manual Title')
    before_json,before_visibility=corrections.CORRECTIONS_FILE.read_bytes(),visibility.read_bytes()
    before_versions,_=snapshot(session)
    plan=plan_virtualdj_sync(session)
    assert len(plan['ambiguous_moves'] if ambiguous else plan['potential_moves'])==(2 if ambiguous else 1)
    result=executor.execute_virtualdj_sync(session,plan)
    assert result['updated_versions']==1 and result['total_play_increase']==5
    assert result['imported_versions']==result['created_songs']==result['added_plays']==0
    versions,_=snapshot(session)
    assert len(versions)==len(before_versions)
    assert versions[4]==before_versions[4]
    assert corrections.CORRECTIONS_FILE.read_bytes()==before_json
    assert visibility.read_bytes()==before_visibility
    assert executor.execute_virtualdj_sync(session)['imported_versions']==0


def test_renamed_candidate_blocks_import_using_size_and_duration(sync):
    session,xml,write,_=sync
    write([(r'Y:\New\Artist - Renamed.mp3',20)])
    tree=ET.parse(xml)
    song=tree.getroot().find('Song')
    song.set('FileSize','123')
    song.find('Infos').set('SongLength','45')
    tree.write(xml,encoding='utf-8')
    before=snapshot(session)
    plan=plan_virtualdj_sync(session)
    assert plan['ambiguous_moves']  # All equally sized/duration missing fixture versions.
    assert executor.execute_virtualdj_sync(session,plan)['imported_versions']==0
    assert snapshot(session)==before


def test_fresh_move_detection_blocks_precomputed_import(sync):
    session,_,write,_=sync
    write([(r'Y:\New\Artist - Track.mp3',20)])
    plan=plan_virtualdj_sync(session)
    assert plan['potential_moves']==plan['ambiguous_moves']==[]
    session.get(SongVersion,5).filename='Artist - Track.mp3'
    session.commit()
    before=snapshot(session)
    assert executor.execute_virtualdj_sync(session,plan)['imported_versions']==0
    assert snapshot(session)==before
