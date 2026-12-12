"""Synchronization previews and explicitly requested, preview-validated execution."""
import hashlib
import json
from pathlib import Path
from threading import Lock
from hmac import compare_digest

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from app.db import get_session
from app.models.song import Song
from app.models.song_version import SongVersion
from app.services import corrections
from app.services.configuration import ConfigurationError
from app.services.sync_planner import plan_virtualdj_sync
from app.services.virtualdj_source import read_xml_snapshot, VirtualDJSourceError
from app.services.sync_executor import execute_virtualdj_sync, StaleSyncPlanError

router = APIRouter(prefix="/sync", tags=["sync"])
_execution_lock = Lock()


class SyncExecutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str = Field(pattern=r"^[a-f0-9]{64}$")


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
        snapshot = read_xml_snapshot()
        source = snapshot.path
        with session.no_autoflush:
            source_snapshot = snapshot.fingerprint()
            corrections_snapshot = _file_snapshot(corrections.CORRECTIONS_FILE, optional=True)
            database_snapshot = _database_snapshot(session)
            plan = plan_virtualdj_sync(session, snapshot=snapshot)
            if (Path(plan["source_path"]).resolve() != source
                    or read_xml_snapshot(source) != snapshot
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


@router.post("/execute")
def execute_sync(request: SyncExecutionRequest, session: Session = Depends(get_session)):
    if not _execution_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Synchronization is already running; request a fresh preview afterward")
    try:
        validated = None
        def prepare_plan(locked_session):
            nonlocal validated
            locked_session.expire_all()
            validated = get_sync_preview(locked_session)
            if not compare_digest(request.preview_id, validated["preview_id"]):
                raise StaleSyncPlanError("Stale preview")
            return validated["plan"]

        applied = execute_virtualdj_sync(session, prepare_plan=prepare_plan)
        summary = validated["summary"]
        skipped = {key: summary[key] for key in (
            "unchanged", "decreased", "unresolved", "missing", "ambiguous_paths",
            "ambiguous_versions", "ambiguous_xml_records", "potential_moves", "ambiguous_moves")}
        skipped["resolvable_not_imported"] = summary["new_resolvable"] - applied["imported_versions"]
        return {"preview_id": request.preview_id, "applied": applied, "skipped": skipped,
                "play_totals": {"existing_version_increase": applied["total_play_increase"],
                                "imported_plays": applied["added_plays"],
                                "total_added_plays": applied["total_play_increase"] + applied["added_plays"],
                                "decreased_plays_skipped": summary["total_play_decrease"]}}
    except StaleSyncPlanError as error:
        raise HTTPException(status_code=409, detail="Synchronization preview is stale; request a fresh preview") from error
    except HTTPException:
        raise
    except OperationalError as error:
        if "locked" in str(error).lower() or "busy" in str(error).lower():
            raise HTTPException(status_code=409, detail="Database is busy; request a fresh preview and retry") from error
        raise HTTPException(status_code=500, detail="Synchronization failed; changes rolled back") from error
    except ConfigurationError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=500, detail="Synchronization failed; changes rolled back") from error
    finally:
        _execution_lock.release()
