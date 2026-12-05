"""Read-only synchronization previews; no execution routes or stored previews."""
import hashlib
import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select

from app.db import get_session
from app.models.song import Song
from app.models.song_version import SongVersion
from app.services import corrections
from app.services.sync_planner import plan_virtualdj_sync
from app.services.virtualdj_source import get_virtualdj_xml_path, VirtualDJSourceError

router = APIRouter(prefix="/sync", tags=["sync"])


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _file_snapshot(path, optional=False):
    path = Path(path).resolve()
    try:
        data = path.read_bytes()
        stat = path.stat()
    except FileNotFoundError as error:
        if optional:
            return {"path": str(path), "exists": False}
        raise VirtualDJSourceError(f"VirtualDJ XML source not found: {path}") from error
    except OSError as error:
        raise VirtualDJSourceError(f"Could not read synchronization input {path}: {error}") from error
    return {"path": str(path), "exists": True, "size_bytes": len(data),
            "modified_time_ns": stat.st_mtime_ns, "sha256": hashlib.sha256(data).hexdigest()}


def _database_snapshot(session):
    return _digest({model.__tablename__: [row.model_dump(mode="json") for row in
                    session.exec(select(model).order_by(model.id)).all()]
                    for model in (Song, SongVersion)})


@router.get("/preview")
def get_sync_preview(session: Session = Depends(get_session)):
    """Fingerprint all planning inputs for future stale-preview checks.

    Move hints overlap missing/new categories and never confirm identities.
    The identifier is a content/state fingerprint, not execution authorization.
    """
    try:
        source = get_virtualdj_xml_path()
        with session.no_autoflush:
            source_snapshot = _file_snapshot(source)
            corrections_snapshot = _file_snapshot(corrections.CORRECTIONS_FILE, optional=True)
            database_snapshot = _database_snapshot(session)
            plan = plan_virtualdj_sync(session)
            if (Path(plan["source_path"]).resolve() != source
                    or _file_snapshot(source) != source_snapshot
                    or _file_snapshot(corrections.CORRECTIONS_FILE, optional=True) != corrections_snapshot
                    or _database_snapshot(session) != database_snapshot):
                raise HTTPException(status_code=409, detail="Synchronization inputs changed; request a fresh preview")
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=500, detail=f"Could not preview synchronization: {error}") from error

    summary = {key: len(plan[key]) for key in ("unchanged", "increased", "decreased", "missing")}
    summary.update(
        new_resolvable=sum(row["resolvable"] for row in plan["newly_played"]),
        unresolved=sum(not row["resolvable"] for row in plan["newly_played"]),
        ambiguous_paths=len(plan["ambiguous"]),
        ambiguous_versions=sum(len(row["stored_versions"]) for row in plan["ambiguous"]),
        ambiguous_xml_records=sum(len(row["xml_records"]) for row in plan["ambiguous"]),
        potential_moves=len(plan["potential_moves"]), ambiguous_moves=len(plan["ambiguous_moves"]),
        total_play_increase=sum(row["difference"] for row in plan["increased"]),
        total_play_decrease=-sum(row["difference"] for row in plan["decreased"]),
    )
    fingerprint = {"schema_version": 1, "source": source_snapshot,
                   "corrections": corrections_snapshot, "database": database_snapshot, "plan": plan}
    return {"preview_id": _digest(fingerprint), "source_snapshot": source_snapshot,
            "corrections_snapshot": corrections_snapshot, "database_snapshot": database_snapshot,
            "summary": summary, "plan": plan}
