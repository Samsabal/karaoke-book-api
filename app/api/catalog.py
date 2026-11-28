"""Persist visibility preferences without applying them to the catalog."""
import json
import ntpath
import os
import re
import tempfile
from pathlib import Path, PureWindowsPath
from threading import Lock

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, field_validator

router = APIRouter(prefix="/catalog", tags=["catalog"])
VISIBILITY_FILE = Path(__file__).resolve().parents[2] / "catalog_visibility.json"
_settings_lock = Lock()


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


def _load_settings():
    try:
        data = json.loads(VISIBILITY_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Visibility settings must be a JSON object")
    CatalogVisibility(excluded_folders=data.get("excluded_folders", []))
    return data


@router.get("/visibility", response_model=CatalogVisibility)
def get_catalog_visibility():
    try:
        data = _load_settings()
        return CatalogVisibility(excluded_folders=data.get("excluded_folders", []))
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=500, detail="Could not read catalog visibility settings") from error


@router.put("/visibility", response_model=CatalogVisibility)
def put_catalog_visibility(settings: CatalogVisibility):
    temporary_path = None
    with _settings_lock:
        try:
            data = _load_settings()
            data["excluded_folders"] = settings.excluded_folders
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".tmp",
                                             dir=VISIBILITY_FILE.parent, delete=False) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(data, temporary, indent=2, ensure_ascii=False)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, VISIBILITY_FILE)
        except (OSError, ValueError) as error:
            raise HTTPException(status_code=500, detail="Could not save catalog visibility settings") from error
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
    return settings
