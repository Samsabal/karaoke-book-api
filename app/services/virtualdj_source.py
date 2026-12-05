"""Shared VirtualDJ source configuration, independent of working directory."""
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class VirtualDJSourceError(OSError):
    """The configured XML source could not be read or parsed."""


def get_virtualdj_xml_path(database_path: str | Path | None = None) -> Path:
    """Explicit reader paths remain supported; relative paths use project root."""
    configured = database_path if database_path is not None else os.environ.get("VIRTUALDJ_XML_PATH")
    path = Path(configured or "database.xml")
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()
