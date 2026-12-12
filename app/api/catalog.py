"""Visibility preferences and filtered public catalog metadata."""
import json
import ntpath
import os
import re
import tempfile
from pathlib import Path, PureWindowsPath
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, field_validator
from sqlmodel import Session, select

from app.db import get_session
from app.models.song import Song
from app.models.song_version import SongVersion
from app.services.writer_coordination import catalog_writer
from app.services.configuration import ConfigurationError, RECOVERY_GUIDANCE

router = APIRouter(prefix="/catalog", tags=["catalog"])
VISIBILITY_FILE = Path(__file__).resolve().parents[2] / "catalog_visibility.json"


class PublicSong(BaseModel):
    id: int
    artist: str
    title: str
    language: str | None


class PublicSongsPage(BaseModel):
    songs: list[PublicSong]
    total: int
    limit: int
    offset: int


@router.get("/songs", response_model=PublicSongsPage)
def get_public_songs(
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
    session: Session = Depends(get_session),
):
    # The evaluator reuses this module's settings validators; import at call time.
    from app.services.catalog_visibility import CatalogVisibilityEvaluator

    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    query = (search or "").strip().casefold()
    visible = {}
    try:
        evaluator = CatalogVisibilityEvaluator()
        rows = session.exec(select(Song, SongVersion.filepath).join(
            SongVersion, SongVersion.song_id == Song.id
        )).all()
        for song, filepath in rows:
            if query and query not in song.artist.casefold() and query not in song.title.casefold():
                continue
            if song.id not in visible and evaluator.is_version_visible(filepath):
                visible[song.id] = song
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=500, detail="Catalog visibility could not be evaluated") from error
    songs = sorted(visible.values(), key=lambda song: (song.artist.casefold(), song.title.casefold(), song.id))
    return PublicSongsPage(
        songs=[PublicSong(id=song.id, artist=song.artist, title=song.title, language=song.language)
               for song in songs[offset:offset + limit]],
        total=len(songs), limit=limit, offset=offset,
    )


def normalize_folder_path(value: str) -> str:
    """Canonical separators and casing-preserving, absolute Windows paths."""
    value = value.strip().replace("/", "\\")
    path = PureWindowsPath(value)
    if (not value or not path.is_absolute() or value.startswith(("\\\\?\\", "\\\\.\\"))
            or not (re.fullmatch(r"[a-zA-Z]:", path.drive) or path.drive.startswith("\\\\"))):
        raise ValueError("Folder paths must be absolute Windows paths")
    components = value.split("\\")
    if re.fullmatch(r"[a-zA-Z]:", path.drive):
        components = components[1:]
    for component in filter(None, components):
        if (component in (".", "..") or component.endswith((" ", "."))
                or re.search(r'[<>:"|?*\x00-\x1f]', component)
                or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", component.split(".")[0])):
            raise ValueError("Invalid Windows folder path")
    return ntpath.normpath(value)


class CatalogVisibility(BaseModel):
    model_config = ConfigDict(extra="forbid")
    excluded_folders: list[str]

    @field_validator("excluded_folders")
    @classmethod
    def validate_folders(cls, values):
        paths = [normalize_folder_path(value) for value in values]
        if len({path.casefold() for path in paths}) != len(paths):
            raise ValueError("Duplicate folder paths")
        return paths


class VersionOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_overrides: dict[str, Literal["include", "exclude", "inherit"]]

    @field_validator("version_overrides")
    @classmethod
    def validate_paths(cls, values):
        normalized = {}
        keys = set()
        for value, state in values.items():
            path = normalize_folder_path(value)
            if value.strip().endswith(("/", "\\")) or not PureWindowsPath(path).name:
                raise ValueError("Version paths must identify a physical file")
            if path.casefold() in keys:
                raise ValueError("Duplicate version paths")
            keys.add(path.casefold())
            normalized[path] = state
        return normalized


def _load_settings():
    try:
        data = json.loads(VISIBILITY_FILE.read_text(encoding="utf-8"))
        return _validate_settings(data)
    except (OSError, ValueError) as error:
        raise ConfigurationError(f"Could not read catalog visibility settings ({VISIBILITY_FILE}). {RECOVERY_GUIDANCE}") from error


def _validate_settings(data):
    if not isinstance(data, dict):
        raise ValueError("Visibility settings must be a JSON object")
    CatalogVisibility(excluded_folders=data.get("excluded_folders", []))
    overrides = VersionOverrides(version_overrides=data.get("version_overrides", {}))
    if "inherit" in overrides.version_overrides.values():
        raise ValueError("Inherited versions must not have a saved override")
    return data


@router.get("/visibility", response_model=CatalogVisibility)
def get_catalog_visibility():
    try:
        data = _load_settings()
        return CatalogVisibility(excluded_folders=data.get("excluded_folders", []))
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@router.put("/visibility", response_model=CatalogVisibility)
def put_catalog_visibility(settings: CatalogVisibility):
    _update_settings(lambda data: data.update(excluded_folders=settings.excluded_folders))
    return settings


@router.get("/visibility/versions", response_model=VersionOverrides)
def get_version_overrides():
    try:
        return VersionOverrides(version_overrides=_load_settings().get("version_overrides", {}))
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@router.put("/visibility/versions", response_model=VersionOverrides)
def put_version_overrides(settings: VersionOverrides):
    """Update supplied filepaths only; inherit removes an override."""
    def update(data):
        overrides = VersionOverrides(version_overrides=data.get("version_overrides", {})).version_overrides
        keys = {path.casefold(): path for path in overrides}
        for path, state in settings.version_overrides.items():
            key = keys.get(path.casefold(), path)
            if state == "inherit":
                overrides.pop(key, None)
            else:
                overrides[key] = state
        data["version_overrides"] = overrides

    data = _update_settings(update)
    return VersionOverrides(version_overrides=data["version_overrides"])


def _update_settings(update):
    """Read, modify and atomically replace the shared settings document."""
    temporary_path = None
    with catalog_writer():
        try:
            data = _load_settings()
            update(data)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".tmp",
                                             dir=VISIBILITY_FILE.parent, delete=False) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(data, temporary, indent=2, ensure_ascii=False)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, VISIBILITY_FILE)
        except (OSError, ValueError) as error:
            if isinstance(error, ConfigurationError):
                raise HTTPException(status_code=500, detail=str(error)) from error
            raise HTTPException(status_code=500, detail="Could not save catalog visibility settings") from error
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
    return data
