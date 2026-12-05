"""Transactional play-count increases only; no metadata or file reconciliation."""
from pathlib import Path

from sqlalchemy import func, update
from sqlmodel import Session, select

from app.models.song import Song
from app.models.song_version import SongVersion
from app.services.sync_planner import plan_virtualdj_sync
from app.services.virtualdj_source import get_virtualdj_xml_path


class StaleSyncPlanError(ValueError):
    """The planned source or stored version no longer matches."""


def execute_virtualdj_sync(session: Session, plan: dict | None = None) -> dict:
    """Apply planned increases atomically, re-planning under a SQLite write lock.

    Owns its transaction. A clean session with only prior reads is supported;
    pending edits or an existing SQLite transaction are rejected untouched.
    Supplied plans are revalidated, never trusted as instructions to overwrite.
    """
    if session.new or session.dirty or session.deleted:
        raise ValueError("Synchronization requires a session without pending changes")
    connection = session.connection()
    if connection.dialect.name != "sqlite":
        raise ValueError("Synchronization requires SQLite")
    if connection.connection.driver_connection.in_transaction:
        raise ValueError("Synchronization must own the SQLite transaction")

    try:
        planned = plan if plan is not None else plan_virtualdj_sync(session)
        session.rollback()  # End any planning/read-only Session transaction.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        source_path = get_virtualdj_xml_path()
        snapshot = source_path.read_bytes()
        current = plan_virtualdj_sync(session)
        if (Path(planned["source_path"]).resolve() != source_path
                or Path(current["source_path"]).resolve() != source_path):
            raise StaleSyncPlanError("Configured XML source changed")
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
        if source_path.read_bytes() != snapshot:
            raise StaleSyncPlanError("XML source changed during revalidation")

        for row in candidates:
            result = session.execute(update(SongVersion).where(
                SongVersion.id == row["version_id"], SongVersion.source == "virtualdj",
                SongVersion.filepath == row["stored_filepath"],
                SongVersion.play_count == row["old_play_count"],
            ).values(play_count=row["new_play_count"]).execution_options(synchronize_session=False))
            if result.rowcount != 1:
                raise StaleSyncPlanError("Version changed before its update")
        for song_id in sorted(affected):
            total = session.exec(select(func.coalesce(func.sum(SongVersion.play_count), 0))
                                 .where(SongVersion.song_id == song_id)).one()
            result = session.execute(update(Song).where(Song.id == song_id).values(play_count=total)
                                     .execution_options(synchronize_session=False))
            if result.rowcount != 1:
                raise StaleSyncPlanError("Affected Song disappeared")
        session.commit()
        session.expire_all()
        return {"updated_versions": len(candidates), "affected_songs": len(affected),
                "total_play_increase": sum(row["difference"] for row in candidates)}
    except Exception:
        session.rollback()
        raise
