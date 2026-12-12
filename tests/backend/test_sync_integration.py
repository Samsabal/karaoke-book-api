"""Exercise real import/sync/validation/visibility with temporary persisted data."""
import json
import xml.etree.ElementTree as ET

import pytest
from sqlmodel import SQLModel, Session, create_engine, select

from app.api import catalog, dashboard, libary, validation
from app.models.song import Song
from app.models.song_version import SongVersion
from app.services import corrections
from app.services.catalog_visibility import CatalogVisibilityEvaluator
from app.services.importer import import_songs, read_virtualdj_database
from app.services.sync_executor import execute_virtualdj_sync
from app.services.sync_planner import plan_virtualdj_sync


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    xml = tmp_path / 'database.xml'
    backup = tmp_path / 'manual_corrections.json'
    backup.write_text('{}')
    visibility = tmp_path / 'catalog_visibility.json'
    monkeypatch.setenv('VIRTUALDJ_XML_PATH', str(xml))
    monkeypatch.setattr(corrections, 'CORRECTIONS_FILE', backup)
    monkeypatch.setattr(catalog, 'VISIBILITY_FILE', visibility)
    paths = {
        'corrected':r'Y:\Excluded\opaque.zip', 'shared':r'Y:\Visible\alternate.zip',
        'hidden':r'Y:\Excluded\hidden.zip', 'blocked':r'Y:\Visible\blocked.zip',
        'included':r'Y:\Excluded\included.zip', 'down':r'Y:\Visible\down.zip',
        'missing':r'Y:\Old\lost.zip', 'move':r'Y:\Old\Artist - Move.mp3',
        'stable':r'Y:\Visible\stable.zip', 'new':r'Y:\New\Artist - New.mp3',
        'new_shared':r'Y:\New\new-copy.zip', 'unresolved':r'Y:\Visible\unknown.zip',
        'new_unresolved':r'Y:\Excluded\mystery.zip', 'moved':r'Y:\Moved\Artist - Move.mp3',
    }
    corrections.save_correction(paths['corrected'], 'Lee Towers', "You'll Never Walk Alone")
    corrections.save_correction(paths['new_shared'], 'Lee Towers', "You'll Never Walk Alone")
    visibility.write_text(json.dumps({
        'excluded_folders':['y:/EXCLUDED/'],
        'version_overrides':{'y:/excluded/INCLUDED.zip':'include', 'y:/VISIBLE/blocked.zip':'exclude'},
        'unrelated':{'preserve':True},
    }, indent=2)+'\n')
    initial = [
        ('corrected',10,'Wrong Artist','Wrong Title'),
        ('shared',3,'Lee Towers',"You'll Never Walk Alone"),
        ('hidden',4,'Hidden Artist','Hidden Song'), ('blocked',2,'Blocked Artist','Blocked Song'),
        ('included',6,'Allowed Artist','Allowed Song'), ('down',8,'Down Artist','Down Song'),
        ('missing',5,'Lost Artist','Lost Song'), ('move',7,'Move Artist','Move Song'),
        ('stable',2,'Stable Artist','Stable Song'), ('new',0,'New Artist','New Song'),
        ('new_shared',0,'Wrong Artist','Wrong Title'), ('unresolved',1,None,None),
    ]
    def write(rows, case_variant=False):
        root = ET.Element('VirtualDJ_Database')
        for key,plays,artist,title in rows:
            filepath = paths[key]
            if case_variant and key=='corrected':
                filepath = 'y:/EXCLUDED/OPAQUE.ZIP'
            # Only the moved pair share technical fingerprints.
            signature = 'move' if key=='moved' else key
            size = 777 if signature=='move' else 1000+list(paths).index(signature)
            song = ET.SubElement(root,'Song',FilePath=filepath,FileSize=str(size))
            ET.SubElement(song,'Infos',PlayCount=str(plays),SongLength='80' if signature=='move' else '100')
            if artist is not None:
                ET.SubElement(song,'Tags',Author=artist,Title=title)
        ET.ElementTree(root).write(xml,encoding='utf-8')
    write(initial)
    engine = create_engine('sqlite:///'+str(tmp_path/'karaoke.db'))
    SQLModel.metadata.create_all(engine)
    yield engine, paths, initial, write, xml, backup, visibility
    engine.dispose()


def persisted_snapshot(session):
    return ([v.model_dump() for v in session.exec(select(SongVersion).order_by(SongVersion.id)).all()],
            [s.model_dump() for s in session.exec(select(Song).order_by(Song.id)).all()])


@pytest.mark.parametrize('case_variant',[False,True])
def test_import_updated_snapshot_sync_visibility_and_repeat(scenario,case_variant):
    engine,paths,initial,write,xml,backup,visibility = scenario
    original_json, original_visibility = backup.read_bytes(), visibility.read_bytes()
    with Session(engine) as session:
        result = import_songs(session,read_virtualdj_database(),played_only=True,batch_size=3)
        assert result == {'processed':12,'imported':9,'skipped':3}
        assert dashboard.get_dashboard_stats(session) == {'songs':8,'versions':9,'plays':47}
        versions = {v.filepath:v for v in session.exec(select(SongVersion)).all()}
        old_versions = {path:v.model_dump() for path,v in versions.items()}
        corrected_song_id = versions[paths['corrected']].song_id
        assert corrected_song_id == versions[paths['shared']].song_id
        corrected_song = session.get(Song,corrected_song_id)
        assert (corrected_song.artist,corrected_song.title)==('Lee Towers',"You'll Never Walk Alone")
    assert backup.read_bytes()==original_json and visibility.read_bytes()==original_visibility

    updated = [(key,15 if key=='corrected' else 1 if key=='down' else 8 if key=='new'
                else 4 if key=='new_shared' else 3 if key=='unresolved' else plays,artist,title)
               for key,plays,artist,title in initial if key not in ('missing','move')]
    updated += [('moved',7,'Move Artist','Move Song'), ('new_unresolved',2,None,None)]
    write(updated,case_variant)
    updated_xml = xml.read_bytes()
    with Session(engine) as session:
        plan = plan_virtualdj_sync(session)
        assert len(plan['increased'])==len(plan['decreased'])==1
        assert {r['filepath'] for r in plan['missing']}=={paths['missing'],paths['move']}
        assert len(plan['potential_moves'])==1 and plan['ambiguous_moves']==[]
        assert plan['potential_moves'][0]['new_filepath']==paths['moved']
        result = execute_virtualdj_sync(session,plan)
        assert result == {'updated_versions':1,'affected_songs':2,'total_play_increase':5,
                          'created_songs':1,'imported_versions':2,'added_plays':12}

    # Reopen the real temporary database to verify committed, not cached state.
    with Session(engine) as session:
        versions = {v.filepath:v for v in session.exec(select(SongVersion)).all()}
        assert len(versions)==11 and paths['moved'] not in versions
        for key in ('missing','move','down','stable','hidden','blocked','included','shared'):
            assert versions[paths[key]].model_dump()==old_versions[paths[key]]
        assert versions[paths['corrected']].play_count==15
        assert versions[paths['new']].play_count==8 and versions[paths['new_shared']].play_count==4
        assert versions[paths['new_shared']].song_id==corrected_song_id
        song = session.get(Song,corrected_song_id)
        assert (song.artist,song.title,song.play_count)==('Lee Towers',"You'll Never Walk Alone",22)
        for song in session.exec(select(Song)).all():
            assert song.play_count==sum(v.play_count for v in versions.values() if v.song_id==song.id)
        assert dashboard.get_dashboard_stats(session)=={'songs':9,'versions':11,'plays':64}

        evaluator = CatalogVisibilityEvaluator()
        assert not evaluator.is_version_visible(paths['corrected'])
        assert not evaluator.is_version_visible(paths['hidden'])
        assert not evaluator.is_version_visible(paths['blocked'])
        assert evaluator.is_version_visible(paths['included'])
        assert evaluator.is_song_visible([paths['corrected'],paths['shared'],paths['new_shared']])
        hidden_song_ids={versions[paths[key]].song_id for key in ('hidden','blocked')}
        expected_visible={v.song_id for v in versions.values()}-hidden_song_ids
        public = catalog.get_public_songs(session=session)
        assert public.total==7 and {s.id for s in public.songs}==expected_visible
        admin = libary.get_songs(session=session,hide_excluded=True,include_total=True)
        assert admin.total==7 and {s.id for s in admin.songs}==expected_visible
        assert len(libary.get_songs(session=session))==9

        unresolved = validation.get_unresolved_songs(session=session)
        assert unresolved['total']==2
        assert {s['filepath'] for s in unresolved['songs']}=={paths['unresolved'],paths['new_unresolved']}
        filtered = validation.get_unresolved_songs(session=session,hide_excluded=True)
        assert filtered['total']==1 and filtered['songs'][0]['filepath']==paths['unresolved']
        before_repeat = persisted_snapshot(session)
        assert execute_virtualdj_sync(session)=={
            'updated_versions':0,'affected_songs':0,'total_play_increase':0,
            'created_songs':0,'imported_versions':0,'added_plays':0}
        assert persisted_snapshot(session)==before_repeat
    assert xml.read_bytes()==updated_xml
    assert backup.read_bytes()==original_json
    assert visibility.read_bytes()==original_visibility
