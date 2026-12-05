"""Bulk correction checks using only in-memory SQLite and temporary backups."""

import json
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlmodel import SQLModel, Session, create_engine, select

from app.api import validation
from app.models.song import Song
from app.models.song_version import SongVersion
from app.services import corrections


@pytest.fixture
def bulk(tmp_path, monkeypatch):
    target = tmp_path / "manual_corrections.json"
    target.write_text('{"old": {"artist": "Old", "title": "Song"}}\n', encoding="utf-8")
    monkeypatch.setattr(corrections, "CORRECTIONS_FILE", target)
    records = [
        {"filepath": f"Y:/folder{i}/opaque.zip", "filename": "opaque.zip",
         "play_count": plays, "file_type": ".zip", "duration_seconds": 100 + i}
        for i, plays in enumerate([15, 25, 50])
    ]
    monkeypatch.setattr(validation, "read_virtualdj_database", lambda _: records)
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session, target, records
    engine.dispose()


def request(records, **changes):
    return validation.BulkSongCorrection(**{
        "filepaths": [r["filepath"] for r in records[:2]],
        "artist": " Queen ", "title": " Song ", **changes,
    })


def assert_empty(session):
    assert session.exec(select(Song)).all() == []
    assert session.exec(select(SongVersion)).all() == []


@pytest.mark.parametrize("merge", [False, True])
def test_bulk_success(bulk, merge):
    session, target, records = bulk
    if merge:
        session.add(Song(artist="QUEEN", title="SONG", normalized_artist="queen",
                         normalized_title="song", play_count=100))
        session.commit()
    result = validation.resolve_songs(request(records), session)
    assert result == {"resolved_files": 2, "total_recovered_plays": 40}
    songs = session.exec(select(Song)).all()
    assert len(songs) == 1
    assert songs[0].play_count == (140 if merge else 40)
    versions = session.exec(select(SongVersion)).all()
    assert {v.filepath: v.play_count for v in versions} == {
        records[0]["filepath"]: 15, records[1]["filepath"]: 25,
    }
    assert all(v.song_id == songs[0].id for v in versions)
    assert {v.duration_seconds for v in versions} == {100, 101}
    backup = json.loads(target.read_text())
    assert backup["old"] == {"artist": "Old", "title": "Song"}
    assert backup[records[0]["filepath"]] == {"artist": "Queen", "title": "Song"}
    assert records[2]["filepath"] not in backup
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("kind, code", [
    ("unknown", 404), ("duplicate", 409), ("imported", 409),
    ("backup", 409), ("tagged", 409), ("parsed", 409),
    ("unplayed", 400), ("artist", 400), ("title", 400),
    ("blank", 400), ("whitespace", 400),
])
def test_validation_before_writes(bulk, monkeypatch, kind, code):
    session, target, records = bulk
    paths = [r["filepath"] for r in records[:2]]
    changes = {}
    if kind == "unknown":
        paths[1] = "unknown"
    elif kind == "duplicate":
        paths[1] = paths[0]
    elif kind == "imported":
        session.add(SongVersion(song_id=1, filepath=paths[1], filename="opaque.zip"))
        session.commit()
    elif kind == "backup":
        corrections.save_correction(paths[1], "Saved", "Title")
    elif kind == "tagged":
        records[1].update(artist="Known", title="Title")
    elif kind == "parsed":
        records[1]["filename"] = "Queen - Song.mp3"
    elif kind == "unplayed":
        records[1]["play_count"] = 0
    elif kind in ("artist", "title"):
        changes[kind] = "   "
    elif kind == "blank":
        paths[1] = " "
    elif kind == "whitespace":
        paths[1] += " "
    before = target.read_bytes()
    saver = Mock(side_effect=AssertionError("Validation must finish before writing"))
    monkeypatch.setattr(validation, "save_correction", saver)
    with pytest.raises(HTTPException) as error:
        validation.resolve_songs(request(records, filepaths=paths, **changes), session)
    assert error.value.status_code == code
    saver.assert_not_called()
    assert target.read_bytes() == before
    assert session.exec(select(Song)).all() == []
    assert len(session.exec(select(SongVersion)).all()) == (1 if kind == "imported" else 0)


def test_empty_selection_rejected():
    with pytest.raises(ValidationError):
        validation.BulkSongCorrection(filepaths=[], artist="Artist", title="Title")


@pytest.mark.parametrize("failure", ["json_second", "replace", "flush", "commit"])
@pytest.mark.parametrize("existed", [False, True])
def test_normal_failures_roll_back_both_stores(bulk, monkeypatch, failure, existed):
    session, target, records = bulk
    if not existed:
        target.unlink()
    before = target.read_bytes() if existed else None
    if failure == "json_second":
        original_save = validation.save_correction
        calls = []
        def fail_second(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise OSError("JSON write failed")
            return original_save(*args, **kwargs)
        monkeypatch.setattr(validation, "save_correction", fail_second)
    elif failure == "replace":
        original_replace = validation.os.replace
        def fail_publish(source, destination):
            if destination == target:
                raise OSError("Atomic JSON replacement failed")
            return original_replace(source, destination)
        monkeypatch.setattr(validation.os, "replace", fail_publish)
    else:
        monkeypatch.setattr(session, failure, Mock(side_effect=RuntimeError("SQLite failure")))
    with pytest.raises(HTTPException) as error:
        validation.resolve_songs(request(records), session)
    assert error.value.status_code == 500
    if failure == "flush":
        monkeypatch.undo()
    assert_empty(session)
    assert (target.read_bytes() if target.exists() else None) == before
    assert sorted(target.parent.iterdir()) == ([target] if existed else [])


def test_corrupt_backup_rejected_without_writes(bulk):
    session, target, records = bulk
    target.write_text("invalid JSON")
    with pytest.raises(HTTPException) as error:
        validation.resolve_songs(request(records), session)
    assert error.value.status_code == 500
    assert target.read_text() == "invalid JSON"
    assert_empty(session)


def test_json_serialization_failure_rolls_back(bulk, monkeypatch):
    session, target, records = bulk
    before = target.read_bytes()
    monkeypatch.setattr(corrections.json, "dump", Mock(side_effect=OSError("Disk full")))
    with pytest.raises(HTTPException) as error:
        validation.resolve_songs(request(records), session)
    assert error.value.status_code == 500
    assert target.read_bytes() == before
    assert_empty(session)
    assert list(target.parent.iterdir()) == [target]


def test_commit_failure_restores_existing_song_total(bulk, monkeypatch):
    session, target, records = bulk
    session.add(Song(artist="Queen", title="Song", normalized_artist="queen",
                     normalized_title="song", play_count=100))
    session.commit()
    before = target.read_bytes()
    monkeypatch.setattr(session, "commit", Mock(side_effect=RuntimeError("Commit failed")))
    with pytest.raises(HTTPException) as error:
        validation.resolve_songs(request(records), session)
    assert error.value.status_code == 500
    assert session.exec(select(Song)).one().play_count == 100
    assert session.exec(select(SongVersion)).all() == []
    assert target.read_bytes() == before


def test_failed_restore_reports_error_and_retains_previous_backup(bulk, monkeypatch):
    session, target, records = bulk
    before = target.read_bytes()
    original_replace = validation.os.replace
    def fail_restore(source, destination):
        if str(source).endswith("previous.json"):
            raise OSError("Restore failed")
        return original_replace(source, destination)
    monkeypatch.setattr(validation.os, "replace", fail_restore)
    monkeypatch.setattr(session, "commit", Mock(side_effect=RuntimeError("Commit failed")))
    with pytest.raises(HTTPException) as error:
        validation.resolve_songs(request(records), session)
    assert error.value.status_code == 500
    assert "JSON restoration failed" in error.value.detail
    assert_empty(session)
    assert next(target.parent.glob("bulk-corrections-*/previous.json")).read_bytes() == before
