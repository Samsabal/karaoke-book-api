"""Transactional count increases and resolvable new versions; no file reconciliation."""
from pathlib import Path
from collections.abc import Callable

from sqlalchemy import func, update
from sqlmodel import Session, select

from app.models.song import Song
from app.models.song_version import SongVersion
from app.services.sync_planner import plan_virtualdj_sync, _path_key
from app.services.importer import import_song, read_virtualdj_database, resolve_import_metadata, _normalize
from app.services.corrections import load_corrections
from app.services.virtualdj_source import get_virtualdj_xml_path, read_xml_snapshot
from app.services.writer_coordination import coordinated_writer


class StaleSyncPlanError(ValueError):
    """The planned source or stored version no longer matches."""


@coordinated_writer
def execute_virtualdj_sync(session: Session, plan: dict | None = None, *,
                          prepare_plan: Callable[[Session], dict] | None = None) -> dict:
    """Apply increases and resolvable imports under one SQLite write lock.

    Owns its transaction. A clean session with only prior reads is supported;
    pending edits or an existing SQLite transaction are rejected untouched.
    Supplied plans are revalidated, never trusted as instructions to overwrite.
    An optional prepare_plan callback validates/returns a plan under the same
    write lock used for execution, without a validation-to-write race window.
    """
    if session.new or session.dirty or session.deleted:
        raise ValueError("Synchronization requires a session without pending changes")
    connection = session.connection()
    if connection.dialect.name != "sqlite":
        raise ValueError("Synchronization requires SQLite")
    if connection.connection.driver_connection.in_transaction:
        raise ValueError("Synchronization must own the SQLite transaction")

    try:
        planned = plan if plan is not None else (plan_virtualdj_sync(session) if prepare_plan is None else None)
        session.rollback()  # End any planning/read-only Session transaction.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if prepare_plan is not None:
            planned = prepare_plan(session)
        source_path = get_virtualdj_xml_path()
        snapshot = read_xml_snapshot(source_path)
        current = plan_virtualdj_sync(session, snapshot=snapshot)
        if (Path(planned["source_path"]).resolve() != source_path
                or Path(current["source_path"]).resolve() != source_path):
            raise StaleSyncPlanError("Configured XML source changed")
        if planned.get("source_snapshot") != snapshot.fingerprint():
            raise StaleSyncPlanError("XML snapshot changed since planning")
        fresh = {row["version_id"]: row for row in current["increased"]}
        fields = ("normalized_filepath", "version_id", "filepath", "stored_filepath",
                  "old_play_count", "new_play_count", "difference")
        candidates, seen, affected = [], set(), set()
        for row in planned["increased"]:
            ident = row["version_id"]
            if ident in seen or ident not in fresh or any(row[field] != fresh[ident][field] for field in fields):
                raise StaleSyncPlanError("Planned increase no longer matches the source/database")
            seen.add(ident)
            version = session.get(SongVersion, ident)
            if version is None or session.get(Song, version.song_id) is None:
                raise StaleSyncPlanError("Planned version has no existing logical Song")
            affected.add(version.song_id)
            candidates.append(row)

        fresh_imports = {row["normalized_filepath"]: row for row in current["newly_played"]}
        existing_paths = {_path_key(path) for path in session.exec(select(SongVersion.filepath)).all()}
        imports, import_keys = [], set()
        # Candidate identities must be reviewed; never duplicate them by import.
        blocked_paths = {
            row["normalized_filepath"] for report in (planned, current)
            for category in ("potential_moves", "ambiguous_moves")
            for row in report.get(category, [])
        }
        proposed_imports = [row for row in planned["newly_played"]
                            if row["resolvable"] and row["normalized_filepath"] not in blocked_paths]
        corrections = load_corrections() if proposed_imports else {}
        records = {_path_key(record["filepath"]): record
                   for record in read_virtualdj_database(snapshot)} if proposed_imports else {}
        songs = session.exec(select(Song)).all() if proposed_imports else []
        known_song_ids = {song.id for song in songs}
        song_cache, ambiguous_songs = {}, set()
        for song in songs:
            key = (_normalize(song.artist), _normalize(song.title))
            if key in song_cache:
                ambiguous_songs.add(key)
            song_cache[key] = song
        for row in proposed_imports:
            key = row["normalized_filepath"]
            if key in import_keys or key not in fresh_imports or row != fresh_imports[key]:
                raise StaleSyncPlanError("Planned import no longer matches the source/database")
            import_keys.add(key)
            if key in existing_paths:
                continue  # Includes versions belonging to a different source.
            record = records.get(key)
            if record is None or record["play_count"] != row["new_play_count"]:
                raise StaleSyncPlanError("Planned import source changed")
            metadata = resolve_import_metadata(record, corrections)
            if metadata != row["metadata"] or not (metadata["artist"] and metadata["title"]):
                raise StaleSyncPlanError("Planned import metadata changed")
            song_key = (_normalize(metadata["artist"]), _normalize(metadata["title"]))
            if song_key in ambiguous_songs:
                raise StaleSyncPlanError("Import matches multiple existing logical Songs")
            imports.append(record)
        if read_xml_snapshot(source_path) != snapshot:
            raise StaleSyncPlanError("XML source changed during revalidation")

        for row in candidates:
            result = session.execute(update(SongVersion).where(
                SongVersion.id == row["version_id"], SongVersion.source == "virtualdj",
                SongVersion.filepath == row["stored_filepath"],
                SongVersion.play_count == row["old_play_count"],
            ).values(play_count=row["new_play_count"]).execution_options(synchronize_session=False))
            if result.rowcount != 1:
                raise StaleSyncPlanError("Version changed before its update")
        created_song_ids = set()
        filepath_cache = set()
        for record in imports:
            version = import_song(session, record, commit=False, song_cache=song_cache,
                                  filepath_cache=filepath_cache, corrections=corrections)
            if version is None:
                raise StaleSyncPlanError("Validated import could not be resolved")
            affected.add(version.song_id)
            if version.song_id not in known_song_ids:
                created_song_ids.add(version.song_id)
        session.flush()
        for song_id in sorted(affected):
            total = session.exec(select(func.coalesce(func.sum(SongVersion.play_count), 0))
                                 .where(SongVersion.song_id == song_id)).one()
            result = session.execute(update(Song).where(Song.id == song_id).values(play_count=total)
                                     .execution_options(synchronize_session=False))
            if result.rowcount != 1:
                raise StaleSyncPlanError("Affected Song disappeared")
        if read_xml_snapshot(source_path) != snapshot:
            raise StaleSyncPlanError("XML source changed before commit")
        session.commit()
        session.expire_all()
        return {"updated_versions": len(candidates), "affected_songs": len(affected),
                "total_play_increase": sum(row["difference"] for row in candidates),
                "created_songs": len(created_song_ids), "imported_versions": len(imports),
                "added_plays": sum(record["play_count"] for record in imports)}
    except Exception:
        session.rollback()
        raise
