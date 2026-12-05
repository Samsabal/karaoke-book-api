"""Sync plans use temporary XML/corrections and read-only in-memory queries."""
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import event
from sqlmodel import SQLModel, Session, create_engine, select

from app.models.song import Song
from app.models.song_version import SongVersion
from app.services import corrections, sync_planner as planner
from app.services.virtualdj_source import VirtualDJSourceError


@pytest.fixture
def source(tmp_path, monkeypatch):
    path = tmp_path / 'database.xml'
    monkeypatch.setenv('VIRTUALDJ_XML_PATH', str(path))
    def write(records):
        root = ET.Element('VirtualDJ_Database')
        for record in records:
            song = ET.SubElement(root, 'Song')
            if record.get('filepath') is not None:
                song.set('FilePath', record['filepath'])
            if 'filesize' in record:
                song.set('FileSize', str(record['filesize']))
            if 'plays' in record:
                infos = ET.SubElement(song, 'Infos', PlayCount=str(record['plays']))
                if 'duration' in record:
                    infos.set('SongLength', str(record['duration']))
            if 'artist' in record or 'title' in record:
                ET.SubElement(song, 'Tags', Author=record.get('artist',''), Title=record.get('title',''))
        ET.ElementTree(root).write(path, encoding='utf-8')
    return path, write


@pytest.fixture
def database():
    engine = create_engine('sqlite://')
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Song(id=1,artist='Stored Artist',title='Stored Title',play_count=999))
        session.commit()
        yield session
    engine.dispose()


def seed(session, filepath, plays, source='virtualdj'):
    session.add(SongVersion(song_id=1,filepath=filepath,filename=filepath.split('\\')[-1],
                            play_count=plays,source=source))
    session.commit()


def test_counts_normalized_paths_and_missing_not_zero(source, database):
    path, write = source
    for name, plays in [('Up',10),('Down',20),('Same',7),('Missing',9),('Zero',0)]:
        seed(database,fr'Y:\Music\{name}.mp3',plays)
    write([{'filepath':'y:/music/UP.mp3','plays':15},
           {'filepath':r'Y:\Music\Down.mp3','plays':5},
           {'filepath':r'Y:\Music\Same.mp3','plays':7},
           {'filepath':r'Y:\Music\Zero.mp3','plays':3}])
    before_xml = path.read_bytes()
    before = [v.model_dump() for v in database.exec(select(SongVersion)).all()]
    plan = planner.plan_virtualdj_sync(database)
    assert plan['source_path'] == str(path)
    assert sorted((r['old_play_count'],r['new_play_count'],r['difference']) for r in plan['increased']) == [(0,3,3),(10,15,5)]
    assert [(r['old_play_count'],r['new_play_count'],r['difference']) for r in plan['decreased']] == [(20,5,-15)]
    assert plan['unchanged'][0]['difference'] == 0
    missing = plan['missing'][0]
    assert missing['filepath'] == r'Y:\Music\Missing.mp3'
    assert missing['old_play_count'] == 9
    assert missing['new_play_count'] is None and missing['difference'] is None
    assert plan['newly_played'] == plan['ambiguous'] == []
    assert path.read_bytes() == before_xml
    assert [v.model_dump() for v in database.exec(select(SongVersion)).all()] == before
    assert database.get(Song,1).play_count == 999


def test_new_files_reuse_metadata_and_corrections_once(source, database, monkeypatch):
    _, write = source
    corrected = r'Y:\New\opaque.zip'
    corrections.save_correction(corrected, 'Manual Artist', 'Manual Title')
    before = corrections.CORRECTIONS_FILE.read_bytes()
    write([{'filepath':r'Y:\New\tagged.zip','plays':5,'artist':'Artist','title':'Title'},
           {'filepath':r'Y:\New\Queen - Song.mp3','plays':4},
           {'filepath':corrected,'plays':3},
           {'filepath':r'Y:\New\unknown.zip','plays':2},
           {'filepath':r'Y:\New\unplayed.zip'}])
    seed(database,r'Y:\New\tagged.zip',1,source='other')
    reader = Mock(wraps=planner.load_corrections)
    monkeypatch.setattr(planner,'load_corrections',reader)
    plan = planner.plan_virtualdj_sync(database)
    new = {r['filepath']:r for r in plan['newly_played']}
    assert len(new) == 4
    assert sum(r['resolvable'] for r in new.values()) == 3
    assert new[corrected]['metadata']['metadata_source'] == 'manual_correction'
    assert new[corrected]['metadata']['artist'] == 'Manual Artist'
    assert all(r['old_play_count']==0 and r['difference']==r['new_play_count'] for r in new.values())
    assert plan['missing'] == []
    reader.assert_called_once_with()
    assert corrections.CORRECTIONS_FILE.read_bytes() == before


def test_ambiguous_source_and_database_paths_are_not_classified(source,database):
    _,write = source
    seed(database,r'Y:\Stored\same.mp3',1)
    seed(database,'y:/stored/SAME.mp3',2)
    seed(database,r'Y:\Xml\same.mp3',9)
    seed(database,r'Y:\Absent\same.mp3',5)
    seed(database,'y:/absent/SAME.mp3',6)
    write([{'filepath':r'Y:\Xml\same.mp3','plays':3},
           {'filepath':'y:/XML/SAME.mp3','plays':4},
           {'filepath':r'Y:\Stored\same.mp3','plays':8}])
    plan = planner.plan_virtualdj_sync(database)
    assert len(plan['ambiguous']) == 3
    assert sorted(len(item['xml_records']) for item in plan['ambiguous']) == [0,1,2]
    assert all(plan[key]==[] for key in ['newly_played','increased','decreased','unchanged','missing'])


@pytest.mark.parametrize('content', ['<broken', '<Other><Song/></Other>', '<VirtualDJ_Database/>',
    '<VirtualDJ_Database><Song><Infos PlayCount="1"/></Song></VirtualDJ_Database>',
    '<VirtualDJ_Database><Song FilePath="relative.mp3"><Infos PlayCount="1"/></Song></VirtualDJ_Database>',
    '<VirtualDJ_Database><Song FilePath="Y:/a.mp3"><Infos PlayCount="bad"/></Song></VirtualDJ_Database>',
    '<VirtualDJ_Database><Song FilePath="Y:/a.mp3"><Infos PlayCount="-1"/></Song></VirtualDJ_Database>'])
def test_invalid_or_incomplete_xml_rejected(source,database,content):
    path,_ = source
    path.write_text(content)
    with pytest.raises(VirtualDJSourceError):
        planner.plan_virtualdj_sync(database)
    assert path.read_text() == content


def test_existing_version_without_explicit_count_rejected(source,database):
    _,write = source
    seed(database,r'Y:\a.mp3',10)
    write([{'filepath':r'Y:\a.mp3'}])
    with pytest.raises(VirtualDJSourceError,match='lacks PlayCount'):
        planner.plan_virtualdj_sync(database)


def test_incomplete_reader_and_changed_snapshot_rejected(source,database,monkeypatch):
    path,write = source
    write([{'filepath':r'Y:\a.mp3','plays':2}])
    real_reader = planner.read_virtualdj_database
    monkeypatch.setattr(planner,'read_virtualdj_database',lambda _:[])
    with pytest.raises(VirtualDJSourceError,match='Incomplete'):
        planner.plan_virtualdj_sync(database)
    def changed(snapshot):
        records = real_reader(snapshot)
        path.write_bytes(path.read_bytes()+b'\n')
        return records
    monkeypatch.setattr(planner,'read_virtualdj_database',changed)
    with pytest.raises(VirtualDJSourceError,match='Source changed'):
        planner.plan_virtualdj_sync(database)


def test_missing_unreadable_source_and_corrupt_corrections_fail(source,database,monkeypatch):
    _,write = source
    with pytest.raises(VirtualDJSourceError):
        planner.plan_virtualdj_sync(database)
    write([{'filepath':r'Y:\a.mp3','plays':2}])
    corrections.CORRECTIONS_FILE.write_text('broken JSON')
    with pytest.raises(ValueError):
        planner.plan_virtualdj_sync(database)
    monkeypatch.setattr(planner,'read_virtualdj_database',Mock(side_effect=PermissionError('Denied')))
    with pytest.raises(VirtualDJSourceError,match='Denied'):
        planner.plan_virtualdj_sync(database)


def test_no_autoflush_or_database_writes(source,database):
    _,write = source
    write([{'filepath':r'Y:\new.mp3','plays':2}])
    database.add(SongVersion(song_id=1,filepath=r'Y:\pending.mp3',filename='pending',play_count=99,source='virtualdj'))
    statements=[]
    def readonly(conn,cursor,statement,parameters,context,executemany):
        statements.append(statement)
        assert statement.lstrip().upper().startswith('SELECT')
    event.listen(database.bind,'before_cursor_execute',readonly)
    try:
        plan = planner.plan_virtualdj_sync(database)
        assert statements and plan['missing']==[]
        assert len(database.new)==1
    finally:
        event.remove(database.bind,'before_cursor_execute',readonly)


@pytest.mark.parametrize('new_name,new_size,new_duration,evidence', [
    ('TRACK.MP3',1000,120.5,['filename','filesize','duration']),
    ('renamed.mp3',1000,120.5,['filesize','duration']),
    ('track.mp3',None,None,['filename']),
    ('track.mp3',2000,120,[]), ('track.mp3',1000,125,[]),
    ('renamed.mp3',1000,None,[]), ('renamed.mp3',None,120,[]),
])
def test_potential_move_evidence_is_conservative(source,database,new_name,new_size,new_duration,evidence):
    _,write = source
    database.add(SongVersion(song_id=1,filepath=r'Y:\Old\track.mp3',filename='track.mp3',
                            filesize=1000,duration_seconds=120,play_count=10,source='virtualdj'))
    database.commit()
    record = {'filepath':'Y:/New/'+new_name,'plays':12}
    if new_size is not None: record['filesize']=new_size
    if new_duration is not None: record['duration']=new_duration
    write([record])
    before=[v.model_dump() for v in database.exec(select(SongVersion)).all()]
    plan=planner.plan_virtualdj_sync(database)
    assert len(plan['potential_moves'])==bool(evidence)
    assert plan['ambiguous_moves']==[]
    assert len(plan['missing'])==len(plan['newly_played'])==1
    if evidence:
        candidate=plan['potential_moves'][0]
        assert candidate['evidence']==evidence and candidate['status']=='candidate'
        assert candidate['old_play_count']==10 and candidate['new_play_count']==12
    assert [v.model_dump() for v in database.exec(select(SongVersion)).all()]==before


@pytest.mark.parametrize('missing_count,new_count',[(1,2),(2,1)])
def test_many_to_one_and_one_to_many_move_candidates_are_ambiguous(source,database,missing_count,new_count):
    _,write=source
    for i in range(missing_count):
        database.add(SongVersion(song_id=1,filepath=fr'Y:\Old{i}\track.mp3',filename='track.mp3',
                                filesize=1000,duration_seconds=120,play_count=10,source='virtualdj'))
    database.commit()
    write([{'filepath':fr'Y:\New{i}\track.mp3','plays':12,'filesize':1000,'duration':120}
           for i in range(new_count)])
    plan=planner.plan_virtualdj_sync(database)
    assert plan['potential_moves']==[]
    assert len(plan['ambiguous_moves'])==2
    assert len(plan['missing'])==missing_count and len(plan['newly_played'])==new_count


def test_zero_play_new_path_can_be_a_move_candidate(source,database):
    _,write=source
    seed(database,r'Y:\Old\track.mp3',10)
    write([{'filepath':r'Y:\New\track.mp3','plays':0}])
    plan=planner.plan_virtualdj_sync(database)
    assert len(plan['potential_moves'])==1
    assert plan['newly_played']==[]
