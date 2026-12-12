import os
import shutil
import tempfile
from pathlib import Path, PureWindowsPath

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import Session, select

from app.db import get_session
from app.models.song import Song
from app.models.song_version import SongVersion
from app.services.importer import read_virtualdj_database
from app.services.validator import validate_song_metadata
from app.services.corrections import load_corrections, save_correction
from app.services.configuration import ConfigurationError
from app.services import corrections as correction_storage
from app.services.catalog_visibility import CatalogVisibilityEvaluator
from app.services.virtualdj_source import get_virtualdj_xml_path, VirtualDJSourceError
from app.services.writer_coordination import coordinated_writer


router = APIRouter(
    prefix="/validation",
    tags=["validation"],
)

def _read_virtualdj_source():
    try:
        return read_virtualdj_database(get_virtualdj_xml_path())
    except VirtualDJSourceError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error

class SongCorrection(BaseModel):
    filepath: str
    artist: str = Field(min_length=1)
    title: str = Field(min_length=1)


class BulkSongCorrection(BaseModel):
    filepaths: list[str] = Field(min_length=1)
    artist: str = Field(min_length=1)
    title: str = Field(min_length=1)

@router.get("/folders")
def get_source_folders():
    """Inventory Y: folders with descendant-inclusive counts, without filtering.

    Full Windows paths identify folders case-insensitively. The first observed
    spelling is retained when the XML contains case variants of the same path.
    """
    root_path = PureWindowsPath("Y:/")
    root = {"name": "Y:", "path": str(root_path), "played_files": 0,
            "plays": 0, "children": []}
    folders = {root_path: root}
    for record in _read_virtualdj_source():
        if not record.get("filepath"):
            continue
        path = PureWindowsPath(record["filepath"])
        if not path.is_absolute() or path.drive.lower() != "y:":
            continue
        parent = root
        ancestors = [root]
        for depth in range(2, len(path.parts)):
            folder = PureWindowsPath(*path.parts[:depth])
            if folder not in folders:
                folders[folder] = {"name": folder.name, "path": str(folder),
                                   "played_files": 0, "plays": 0, "children": []}
                parent["children"].append(folders[folder])
            parent = folders[folder]
            ancestors.append(parent)
        plays = record.get("play_count") or 0
        if plays > 0:
            for folder in ancestors:
                folder["played_files"] += 1
                folder["plays"] += plays
    for folder in folders.values():
        folder["children"].sort(key=lambda child: child["name"].casefold())
    return root


@router.get("/stats")
def get_validation_stats(session: Session = Depends(get_session)):
    """
    Analyze played VirtualDJ records and report
    metadata validation statistics.
    """

    records = _read_virtualdj_source()

    imported_filepaths = set(
    session.exec(select(SongVersion.filepath)).all()
)

    played_records = [
        record
        for record in records
        if (record.get("play_count") or 0) > 0
    ]

    stats = {
        "played_versions": len(played_records),
        "resolved": 0,
        "unresolved": 0,
        "needs_validation": 0,
        "tagged": 0,
        "filename_parsed": 0,
        "unresolved_plays": 0,
    }

    for record in played_records:
        result = validate_song_metadata(record)
        if record.get("filepath") in imported_filepaths:
            if not (result["artist"] and result["title"]):
                stats["resolved"] += 1
                continue

        if result["artist"] and result["title"]:
            stats["resolved"] += 1
        else:
            stats["unresolved"] += 1
            stats["unresolved_plays"] += record.get("play_count") or 0

        if result["needs_validation"]:
            stats["needs_validation"] += 1

        if result["metadata_source"] == "virtualdj_tags":
            stats["tagged"] += 1

        elif result["metadata_source"] == "filename":
            stats["filename_parsed"] += 1

    return stats

@router.get("/unresolved")
def get_unresolved_songs(
    limit: int = 100,
    offset: int = 0,
    session: Session = Depends(get_session),
    search: str | None = None,
    hide_excluded: bool = False,
):
    """
    Return unresolved played VirtualDJ records.

    Highest play counts appear first.
    """

    limit = max(1, min(limit, 500))
    offset = max(0, offset)

    unresolved = _get_unresolved_songs(session, hide_excluded=hide_excluded)
    query = (search or "").strip().casefold()
    if query:
        unresolved = [
            song for song in unresolved
            if any(query in (song[field] or "").casefold()
                   for field in ("filename", "tagged_artist", "tagged_title"))
        ]

    return {
        "total": len(unresolved),
        "limit": limit,
        "offset": offset,
        "songs": unresolved[offset:offset + limit],
    }


def _get_unresolved_songs(session: Session, hide_excluded: bool = False) -> list[dict]:
    records = _read_virtualdj_source()

    imported_filepaths = set(
        session.exec(select(SongVersion.filepath)).all()
    )

    unresolved = []

    for record in records:
        play_count = record.get("play_count") or 0

        if record.get("filepath") in imported_filepaths:
            continue

        if play_count <= 0:
            continue

        result = validate_song_metadata(record)

        if result["artist"] and result["title"]:
            continue

        unresolved.append({
            "filepath": record.get("filepath"),
            "filename": record.get("filename"),
            "tagged_artist": record.get("artist"),
            "tagged_title": record.get("title"),
            "play_count": play_count,
            "metadata_source": result["metadata_source"],
        })

    if hide_excluded:
        try:
            evaluator = CatalogVisibilityEvaluator()
            unresolved = [song for song in unresolved if evaluator.is_version_visible(song["filepath"])]
        except (OSError, ValueError) as error:
            raise HTTPException(status_code=500, detail=str(error) if isinstance(error, ConfigurationError) else "Catalog visibility could not be evaluated") from error

    unresolved.sort(
        key=lambda song: song["play_count"],
        reverse=True,
    )

    return unresolved


@router.get("/unresolved/duplicate-groups")
def get_unresolved_duplicate_groups(
    limit: int = 25,
    offset: int = 0,
    session: Session = Depends(get_session),
    hide_excluded: bool = False,
):
    """List duplicate filenames; matching names do not establish song identity."""
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    grouped = {}
    for song in _get_unresolved_songs(session, hide_excluded=hide_excluded):
        if song["filename"]:
            grouped.setdefault(song["filename"].casefold(), []).append(song)
    groups = [
        {
            "filename": songs[0]["filename"],
            "version_count": len(songs),
            "combined_plays": sum(song["play_count"] for song in songs),
            "song": songs[0],  # Representative for the existing correction panel.
        }
        for songs in grouped.values() if len(songs) >= 2
    ]
    groups.sort(key=lambda group: (-group["combined_plays"], group["filename"].casefold()))
    return {"total": len(groups), "limit": limit, "offset": offset,
            "groups": groups[offset:offset + limit]}


@router.get("/unresolved/duplicates")
def get_unresolved_duplicates(
    filepath: str,
    session: Session = Depends(get_session),
    hide_excluded: bool = False,
):
    """Preview other unresolved played files with the same filename."""
    unresolved = _get_unresolved_songs(session, hide_excluded=hide_excluded)
    selected = next(
        (song for song in unresolved if song["filepath"] == filepath),
        None,
    )
    if selected is None:
        raise HTTPException(status_code=404, detail="Unresolved file not found")

    filename = (selected["filename"] or "").casefold()
    matches = [
        {
            "filepath": song["filepath"],
            "filename": song["filename"],
            "play_count": song["play_count"],
        }
        for song in unresolved
        if song["filepath"] != filepath
        and (song["filename"] or "").casefold() == filename
    ]

    return {
        "songs": matches,
        "total_matching_plays": sum(song["play_count"] for song in matches),
    }

@router.post("/resolve-bulk")
@coordinated_writer
def resolve_songs(
    correction: BulkSongCorrection,
    session: Session = Depends(get_session),
):
    """Resolve explicitly selected files, rolling back normal request failures.

    SQLite and JSON cannot share a commit: process crashes and failed backup
    restoration are not fully covered. No durable recovery journal is used.
    """
    artist, title = correction.artist.strip(), correction.title.strip()
    filepaths = correction.filepaths
    if not artist or not title or any(not path.strip() for path in filepaths):
        raise HTTPException(status_code=400, detail="Filepaths, artist and title are required")
    if len(set(filepaths)) != len(filepaths):
        raise HTTPException(status_code=409, detail="Duplicate filepaths")
    # Reject rather than silently changing an explicitly selected filepath.
    if any(path != path.strip() for path in filepaths):
        raise HTTPException(status_code=400, detail="Filepaths must not have surrounding whitespace")

    target = correction_storage.CORRECTIONS_FILE
    workspace = None
    published = False
    keep_backup = False
    try:
        # Serialize SQLite writers before reading validation/aggregation state.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        session.expire_all()
        records = {record["filepath"]: record for record in _read_virtualdj_source()}
        imported = set(session.exec(select(SongVersion.filepath)).all())
        existing = load_corrections(target)
        selected = []
        for filepath in filepaths:
            if filepath in imported or filepath in existing:
                raise HTTPException(status_code=409, detail=f"File already resolved: {filepath}")
            original = records.get(filepath)
            if original is None:
                raise HTTPException(status_code=404, detail=f"File not found: {filepath}")
            if (original.get("play_count") or 0) <= 0:
                raise HTTPException(status_code=400, detail=f"File has no plays: {filepath}")
            validation = validate_song_metadata(original)
            if validation["artist"] and validation["title"]:
                raise HTTPException(status_code=409, detail=f"File has resolvable metadata: {filepath}")
            selected.append(original)

        # All selections are valid before staging either store.
        workspace = Path(tempfile.mkdtemp(prefix="bulk-corrections-", dir=target.parent))
        staged = workspace / "staged.json"
        backup = workspace / "previous.json"
        existed = target.exists()
        if existed:
            shutil.copyfile(target, backup)
            shutil.copyfile(backup, staged)
        else:
            staged.write_text("{}", encoding="utf-8")
        for original in selected:
            _apply_song_resolution(original, artist, title, session)
            save_correction(original["filepath"], artist, title, path=staged)
        session.flush()
        total_plays = sum(record.get("play_count") or 0 for record in selected)
        os.replace(staged, target)
        published = True
        session.commit()
    except Exception as error:
        recovery_errors = []
        try:
            session.rollback()
        except Exception:
            recovery_errors.append("SQLite rollback failed")
        if published:
            try:
                if existed:
                    os.replace(backup, target)
                else:
                    target.unlink()
            except OSError:
                keep_backup = True
                recovery_errors.append(f"JSON restoration failed; recovery files: {workspace}")
        if recovery_errors:
            raise HTTPException(status_code=500, detail="; ".join(recovery_errors)) from error
        if isinstance(error, HTTPException):
            raise
        raise HTTPException(status_code=500, detail=str(error) if isinstance(error, ConfigurationError) else "Bulk correction failed; changes rolled back") from error
    finally:
        if workspace is not None and not keep_backup:
            shutil.rmtree(workspace, ignore_errors=True)

    return {"resolved_files": len(selected), "total_recovered_plays": total_plays}


@router.post("/edit-metadata")
@coordinated_writer
def edit_song_metadata(
    correction: BulkSongCorrection,
    session: Session = Depends(get_session),
):
    """Edit explicit existing versions with normal-failure rollback.

    As with bulk resolution, process crashes and failed JSON restoration are
    not fully covered. Existing destination Song display metadata is retained
    so its unrelated versions are unaffected.
    """
    artist, title = correction.artist.strip(), correction.title.strip()
    paths = correction.filepaths
    if not artist or not title or any(not path.strip() or path != path.strip() for path in paths):
        raise HTTPException(status_code=400, detail="Valid filepaths, artist and title are required")
    if len(set(paths)) != len(paths):
        raise HTTPException(status_code=409, detail="Duplicate filepaths")

    target = correction_storage.CORRECTIONS_FILE
    workspace = None
    published = False
    keep_backup = False
    try:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        session.expire_all()
        versions = session.exec(select(SongVersion).where(SongVersion.filepath.in_(paths))).all()
        by_path = {}
        for version in versions:
            if version.filepath in by_path:
                raise HTTPException(status_code=409, detail="Ambiguous existing filepath")
            by_path[version.filepath] = version
        if any(path not in by_path for path in paths):
            raise HTTPException(status_code=404, detail="Existing version not found")
        songs = session.exec(select(Song)).all()
        by_id = {song.id: song for song in songs}
        if any(version.song_id not in by_id for version in versions):
            raise HTTPException(status_code=409, detail="Version has no logical Song")
        normalize = lambda value: " ".join(value.casefold().split())
        matches = [song for song in songs
                   if normalize(song.artist) == normalize(artist)
                   and normalize(song.title) == normalize(title)]
        if len(matches) > 1:
            raise HTTPException(status_code=409, detail="Ambiguous destination Songs")
        load_corrections(target)  # Validate the complete backup before writes.

        workspace = Path(tempfile.mkdtemp(prefix="metadata-edit-", dir=target.parent))
        staged, backup = workspace / "staged.json", workspace / "previous.json"
        existed = target.exists()
        if existed:
            shutil.copyfile(target, backup)
            shutil.copyfile(backup, staged)
        else:
            staged.write_text("{}", encoding="utf-8")
        destination = matches[0] if matches else Song(
            artist=artist, title=title,
            normalized_artist=normalize(artist), normalized_title=normalize(title),
        )
        session.add(destination)
        session.flush()
        affected = {version.song_id for version in versions} | {destination.id}
        total_plays = sum(version.play_count for version in versions)
        for version in versions:
            version.song_id = destination.id
            session.add(version)
            # A matched Song retains its display spelling; back up those same
            # values rather than the differently capitalized request values.
            save_correction(version.filepath, destination.artist, destination.title, path=staged)
        session.flush()
        for song_id in affected:
            song = destination if song_id == destination.id else by_id[song_id]
            count, plays = session.exec(select(
                func.count(SongVersion.id), func.coalesce(func.sum(SongVersion.play_count), 0)
            ).where(SongVersion.song_id == song_id)).one()
            if not count and song_id != destination.id:
                session.delete(song)
            else:
                song.play_count = plays
                session.add(song)
        session.flush()
        destination_id = destination.id
        os.replace(staged, target)
        published = True
        session.commit()
    except Exception as error:
        recovery_errors = []
        try:
            session.rollback()
        except Exception:
            recovery_errors.append("SQLite rollback failed")
        if published:
            try:
                if existed:
                    os.replace(backup, target)
                else:
                    target.unlink()
            except OSError:
                keep_backup = True
                recovery_errors.append(f"JSON restoration failed; recovery files: {workspace}")
        if recovery_errors:
            raise HTTPException(status_code=500, detail="; ".join(recovery_errors)) from error
        if isinstance(error, HTTPException):
            raise
        raise HTTPException(status_code=500, detail=str(error) if isinstance(error, ConfigurationError) else "Metadata edit failed; changes rolled back") from error
    finally:
        if workspace is not None and not keep_backup:
            shutil.rmtree(workspace, ignore_errors=True)
    return {"updated_files": len(versions), "total_plays": total_plays, "song_id": destination_id}


@router.post("/resolve")
@coordinated_writer
def resolve_song(
    correction: SongCorrection,
    session: Session = Depends(get_session),
):
    """Resolve one file under the shared writer gate and a SQLite write lock."""
    try:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        session.expire_all()
        return _resolve_song(correction, session)
    except Exception:
        session.rollback()
        raise


def _resolve_song(
    correction: SongCorrection,
    session: Session,
):
    """
    Manually resolve a played VirtualDJ record.

    Reuse an existing logical song when possible,
    otherwise create a new one.
    """

    filepath = correction.filepath.strip()
    artist = correction.artist.strip()
    title = correction.title.strip()

    if not filepath or not artist or not title:
        raise HTTPException(
            status_code=400,
            detail="Filepath, artist and title are required",
        )

    # Prevent importing the same physical file twice.
    existing_version = session.exec(
        select(SongVersion).where(
            SongVersion.filepath == filepath
        )
    ).first()

    if existing_version:
        raise HTTPException(
            status_code=409,
            detail="This file is already imported",
        )

    # Locate the original VirtualDJ record.
    records = _read_virtualdj_source()

    original = next(
        (
            record
            for record in records
            if record.get("filepath") == filepath
        ),
        None,
    )

    if original is None:
        raise HTTPException(
            status_code=404,
            detail="File not found in VirtualDJ database",
        )

    play_count = original.get("play_count") or 0

    if play_count <= 0:
        raise HTTPException(
            status_code=400,
            detail="Only played files can be resolved for now",
        )

    # Only manually resolve records that our importer
    # currently considers unresolved.
    validation = validate_song_metadata(original)

    if validation["artist"] and validation["title"]:
        raise HTTPException(
            status_code=409,
            detail="This file already has resolvable metadata",
        )

    # Check whether the correction is already backed up.
    # This also validates that the JSON file is readable.
    try:
        existing_corrections = load_corrections()
    except (OSError, ValueError) as error:
        session.rollback()
        raise HTTPException(
            status_code=500,
            detail=str(error),
        ) from error

    if filepath in existing_corrections:
        session.rollback()
        raise HTTPException(
            status_code=409,
            detail="This file already has a saved manual correction",
        )

    song, version = _apply_song_resolution(original, artist, title, session, recalculate_total=True)

    # Save the correction to JSON before committing SQLite.
    try:
        save_correction(filepath, artist, title)
    except (OSError, ValueError) as error:
        session.rollback()
        raise HTTPException(
            status_code=500,
            detail=str(error) if isinstance(error, ConfigurationError) else "Could not save manual correction backup",
        ) from error

    try:
        session.commit()
    except Exception:
        session.rollback()
        raise HTTPException(
            status_code=500,
            detail=(
                "Database save failed. The correction was preserved "
                "in manual_corrections.json but may need to be reimported."
            ),
        ) from None

    session.refresh(song)
    session.refresh(version)

    return {
        "status": "resolved",
        "song_id": song.id,
        "version_id": version.id,
        "artist": song.artist,
        "title": song.title,
        "version_plays": version.play_count,
        "total_song_plays": song.play_count,
    }


def _apply_song_resolution(original: dict, artist: str, title: str, session: Session, *, recalculate_total=False):
    """Stage a validated version, optionally recalculating its Song total."""
    filepath = original["filepath"]
    play_count = original.get("play_count") or 0
    normalized_artist = " ".join(artist.casefold().split())
    normalized_title = " ".join(title.casefold().split())

    song = session.exec(
        select(Song).where(
            Song.normalized_artist == normalized_artist,
            Song.normalized_title == normalized_title,
        )
    ).first()

    if song is None:
        song = Song(
            artist=artist,
            title=title,
            normalized_artist=normalized_artist,
            normalized_title=normalized_title,
        )
        session.add(song)
        session.flush()

    version = SongVersion(
        song_id=song.id,
        filepath=filepath,
        filename=original.get("filename") or "",
        file_type=original.get("file_type"),
        filesize=original.get("filesize"),
        duration_seconds=original.get("duration_seconds"),
        play_count=play_count,
        source="virtualdj",
    )

    session.add(song)
    session.add(version)
    if recalculate_total:
        session.flush()
        song.play_count = session.exec(select(func.coalesce(func.sum(SongVersion.play_count), 0))
                                       .where(SongVersion.song_id == song.id)).one()
    else:
        song.play_count += play_count

    return song, version
