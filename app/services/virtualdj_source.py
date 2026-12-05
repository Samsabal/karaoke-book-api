"""Shared VirtualDJ source configuration, independent of working directory."""
import os
import hashlib
from dataclasses import dataclass
from pathlib import Path
import xml.etree.ElementTree as ET

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class VirtualDJSourceError(OSError):
    """The configured XML source could not be read or parsed."""


def _identity(stat):
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


@dataclass(frozen=True)
class XMLSnapshot:
    path: Path
    data: bytes
    identity: tuple

    def fingerprint(self):
        return {"path": str(self.path), "exists": True, "size_bytes": len(self.data),
                "modified_time_ns": self.identity[3],
                "sha256": hashlib.sha256(self.data).hexdigest(),
                "file_identity": list(self.identity)}

    def root(self):
        try:
            return ET.fromstring(self.data)
        except ET.ParseError as error:
            raise VirtualDJSourceError(f"Invalid VirtualDJ XML source {self.path}: {error}") from error


def read_xml_snapshot(database_path=None):
    """Read twice through one handle; reject mutations and path replacement.

    Parsing and hashing subsequently use only these immutable bytes. This is
    observation, not a filesystem lock or proof an export is semantically complete.
    """
    path = get_virtualdj_xml_path(database_path)
    try:
        before = _identity(path.stat())
        with path.open("rb") as file:
            opened = _identity(os.fstat(file.fileno()))
            data = file.read()
            file.seek(0)
            repeated = file.read()
            after = _identity(os.fstat(file.fileno()))
        published = _identity(path.stat())
        # Windows can report different ctime values through stat and fstat;
        # compare ctime only within the same API, all other fields across both.
        if (before[:4] != opened[:4] or opened != after or before != published
                or len(data) != after[2] or data != repeated):
            raise VirtualDJSourceError(f"VirtualDJ XML source changed during reading: {path}; retry a stable snapshot")
        snapshot = XMLSnapshot(path, data, published)
        snapshot.root()  # Reject malformed input before any consumer can write.
        return snapshot
    except FileNotFoundError as error:
        raise VirtualDJSourceError(f"VirtualDJ XML source not found: {path}") from error
    except VirtualDJSourceError:
        raise
    except OSError as error:
        raise VirtualDJSourceError(f"Could not read VirtualDJ XML source {path}: {error}") from error


def get_virtualdj_xml_path(database_path: str | Path | None = None) -> Path:
    """Explicit reader paths remain supported; relative paths use project root."""
    configured = database_path if database_path is not None else os.environ.get("VIRTUALDJ_XML_PATH")
    path = Path(configured or "database.xml")
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()
