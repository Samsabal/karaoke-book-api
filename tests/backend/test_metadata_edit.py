"""Existing metadata edits never use live data or correction files."""
import json
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlmodel import SQLModel, Session, create_engine, select

from app.api import validation
from app.models.song import Song
from app.models.song_version import SongVersion
from app.services import corrections


@pytest.fixture
def edit(tmp_path, monkeypatch):
    target = tmp_path / "corrections.json"
    target.write_text('{}')
    monkeypatch.setattr(corrections, "CORRECTIONS_FILE", target)
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        source = Song(artist="You'll never walk alone", title="Lee Towers",
                      normalized_artist="you'll never walk alone", normalized_title="lee towers",
                      play_count=392)
        session.add(source)
        session.flush()
        paths = [f"Y:/folder{i}/NZ - You'll never walk alone - Lee Towers.mpg" for i in range(3)]
        for path, plays in zip(paths, [232, 153, 7]):
            session.add(SongVersion(song_id=source.id, filepath=path,
                                    filename=path.split('/')[-1], play_count=plays))
            corrections.save_correction(path, source.artist, source.title)
        session.commit()
        yield session, target, paths
    engine.dispose()


def request(paths, **changes):
    return validation.BulkSongCorrection(**{
        "filepaths": paths[:2], "artist": " Lee Towers ",
        "title": " You'll never walk alone ", **changes,
    })


def snapshot(session):
    return ([s.model_dump() for s in session.exec(select(Song).order_by(Song.id)).all()],
            [v.model_dump() for v in session.exec(select(SongVersion).order_by(SongVersion.id)).all()])


@pytest.mark.parametrize("all_versions", [False, True])
def test_shared_song_selection_and_totals(edit, all_versions):
    session, target, paths = edit
    selected = paths if all_versions else paths[:2]
    result = validation.edit_song_metadata(request(paths, filepaths=selected), session)
    assert result['updated_files'] == len(selected)
    assert result['total_plays'] == (392 if all_versions else 385)
    versions = session.exec(select(SongVersion).order_by(SongVersion.id)).all()
    assert [v.play_count for v in versions] == [232, 153, 7]
    assert versions[0].song_id == versions[1].song_id == result['song_id']
    songs = session.exec(select(Song)).all()
    assert sum(s.play_count for s in songs) == 392
    destination = session.get(Song, result['song_id'])
    assert (destination.artist, destination.title) == ('Lee Towers', "You'll never walk alone")
    assert destination.play_count == result['total_plays']
    if all_versions:
        assert len(songs) == 1  # Empty source removed.
    else:
        original = session.get(Song, versions[2].song_id)
        assert original.play_count == 7
        assert original.artist == "You'll never walk alone"
    saved = json.loads(target.read_text())
    assert saved[paths[0]] == {'artist':'Lee Towers', 'title':"You'll never walk alone"}
    assert saved[paths[2]]['artist'] == ('Lee Towers' if all_versions else "You'll never walk alone")


def test_merge_existing_destination_with_unrelated_version(edit):
    session, target, paths = edit
    # Null normalization fields must not cause a duplicate logical Song.
    destination = Song(artist='LEE TOWERS', title="You'll Never Walk Alone", play_count=20)
    session.add(destination)
    session.flush()
    destination_id = destination.id
    session.add(SongVersion(song_id=destination_id, filepath='other', filename='other', play_count=20))
    session.commit()
    result = validation.edit_song_metadata(request(paths), session)
    assert result['song_id'] == destination_id
    assert session.get(Song, destination_id).play_count == 405
    assert session.get(Song, destination_id).artist == 'LEE TOWERS'
    assert len(session.exec(select(Song)).all()) == 2
    assert sum(s.play_count for s in session.exec(select(Song)).all()) == 412
    saved = json.loads(target.read_text())
    for path in paths[:2]:
        assert saved[path] == {'artist': 'LEE TOWERS', 'title': "You'll Never Walk Alone"}
    assert saved[paths[2]]['artist'] == "You'll never walk alone"


def test_case_only_edit_keeps_relationships_and_consistent_backup(edit):
    session, target, paths = edit
    before = snapshot(session)
    session.rollback()
    result = validation.edit_song_metadata(request(
        paths, filepaths=paths[:1], artist="YOU'LL NEVER WALK ALONE", title='LEE TOWERS'
    ), session)
    assert result['updated_files'] == 1
    assert result['total_plays'] == 232
    assert snapshot(session) == before
    saved = json.loads(target.read_text())
    song = session.get(Song, result['song_id'])
    assert saved[paths[0]] == {'artist': song.artist, 'title': song.title}
    assert saved[paths[1]] == saved[paths[2]] == saved[paths[0]]


def test_multiple_source_songs_and_noop(edit):
    session, target, paths = edit
    first = validation.edit_song_metadata(request(paths, filepaths=paths[:1]), session)
    session.rollback()  # End any read transaction before the next request.
    second = validation.edit_song_metadata(request(paths), session)
    assert first['song_id'] == second['song_id']
    session.rollback()
    third = validation.edit_song_metadata(request(paths), session)
    assert second == third
    assert sum(s.play_count for s in session.exec(select(Song)).all()) == 392


@pytest.mark.parametrize('kind,code', [('unknown',404),('duplicate',409),('blank',400),
                                     ('artist',400),('ambiguous',409),('corrupt',500)])
def test_validation_before_writes(edit, monkeypatch, kind, code):
    session, target, paths = edit
    changes = {}
    if kind == 'unknown': changes['filepaths'] = [paths[0], 'missing']
    elif kind == 'duplicate': changes['filepaths'] = [paths[0],paths[0]]
    elif kind == 'blank': changes['filepaths'] = [' ']
    elif kind == 'artist': changes['artist'] = ' '
    elif kind == 'corrupt': target.write_text('invalid JSON')
    elif kind == 'ambiguous':
        for _ in range(2): session.add(Song(artist='Lee Towers',title="You'll never walk alone"))
        session.commit()
    before = snapshot(session)
    session.rollback()
    backup = target.read_bytes()
    saver = Mock(side_effect=AssertionError('Must validate first'))
    monkeypatch.setattr(validation, 'save_correction', saver)
    with pytest.raises(HTTPException) as error:
        validation.edit_song_metadata(request(paths, **changes), session)
    assert error.value.status_code == code
    saver.assert_not_called()
    assert snapshot(session) == before
    assert target.read_bytes() == backup


@pytest.mark.parametrize('failure', ['json', 'publish', 'flush', 'commit'])
@pytest.mark.parametrize('existed', [True,False])
def test_failures_restore_sqlite_and_json(edit, monkeypatch, failure, existed):
    session, target, paths = edit
    before = snapshot(session)
    session.rollback()
    if not existed: target.unlink()
    backup = target.read_bytes() if existed else None
    if failure == 'json':
        real_save = validation.save_correction
        calls = []
        def save(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2: raise OSError('Disk full')
            return real_save(*args, **kwargs)
        monkeypatch.setattr(validation, 'save_correction', save)
    elif failure == 'publish':
        replace = validation.os.replace
        def publish(source, destination):
            if destination == target: raise OSError('Replace failed')
            return replace(source, destination)
        monkeypatch.setattr(validation.os, 'replace', publish)
    else:
        monkeypatch.setattr(session, failure, Mock(side_effect=RuntimeError('SQLite failed')))
    with pytest.raises(HTTPException) as error:
        validation.edit_song_metadata(request(paths), session)
    assert error.value.status_code == 500
    if failure == 'flush': monkeypatch.undo()
    assert snapshot(session) == before
    assert (target.read_bytes() if target.exists() else None) == backup
    assert sorted(target.parent.iterdir()) == ([target] if existed else [])
