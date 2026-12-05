"""Read-only VirtualDJ comparison; missing paths imply no deletion or move."""
from collections import defaultdict
from pathlib import PureWindowsPath
import xml.etree.ElementTree as ET

from sqlmodel import Session, select

from app.api.catalog import normalize_folder_path
from app.models.song_version import SongVersion
from app.services.corrections import load_corrections
from app.services.importer import read_virtualdj_database, resolve_import_metadata
from app.services.virtualdj_source import get_virtualdj_xml_path, VirtualDJSourceError


def _path_key(filepath: str) -> str:
    normalized = normalize_folder_path(filepath)
    if not PureWindowsPath(normalized).name or filepath.strip().endswith(("\\", "/")):
        raise ValueError("A physical filepath is required")
    return normalized.casefold()


def _read_source():
    """Check structure/counts and reject a source that changes during parsing.

    Missing PlayCount is valid for new, unplayed XML records (importer default),
    but cannot safely establish a changed count for an existing version.
    """
    path = get_virtualdj_xml_path()
    try:
        snapshot = path.read_bytes()
        root = ET.fromstring(snapshot)
        elements = root.findall("Song")
        if root.tag != "VirtualDJ_Database" or not elements:
            raise ValueError("Expected a nonempty VirtualDJ_Database")
        if len(list(root.iter("Song"))) != len(elements):
            raise ValueError("Unexpected nested Song records")
        explicit_counts = set()
        expected = []
        for element in elements:
            filepath = element.get("FilePath")
            if not filepath:
                raise ValueError("Song is missing FilePath")
            key = _path_key(filepath)
            infos = element.find("Infos")
            count = infos.get("PlayCount") if infos is not None else None
            plays = int(count) if count is not None else 0
            if plays < 0:
                raise ValueError("Negative PlayCount")
            if count is not None:
                explicit_counts.add(key)
            expected.append((filepath, plays))
        records = read_virtualdj_database(path)
        if [(r.get("filepath"), r.get("play_count")) for r in records] != expected:
            raise ValueError("Incomplete source parsing")
        if path.read_bytes() != snapshot:
            raise ValueError("Source changed during reading; retry with a stable XML snapshot")
        return path, records, explicit_counts
    except (OSError, ET.ParseError, ValueError) as error:
        raise VirtualDJSourceError(f"Cannot plan synchronization from {path}: {error}") from error


def plan_virtualdj_sync(session: Session) -> dict:
    """Compare a validated XML snapshot to VirtualDJ versions without mutation.

    Ambiguous paths are reported separately and excluded from all actionable
    categories. Missing paths have no new count/delta: absence is not zero plays.
    No identity inference, metadata update, deletion, or visibility filtering.
    """
    path, records, explicit_counts = _read_source()
    corrections = load_corrections()
    source, stored = defaultdict(list), defaultdict(list)
    for record in records:
        source[_path_key(record["filepath"])].append(record)
    with session.no_autoflush:
        versions = session.exec(select(SongVersion).where(SongVersion.source == "virtualdj")).all()
    for version in versions:
        if version.play_count < 0:
            raise ValueError(f"Invalid stored play count for version {version.id}")
        stored[_path_key(version.filepath)].append(version)

    plan = {"source_path": str(path), "newly_played": [], "increased": [],
            "decreased": [], "unchanged": [], "missing": [], "ambiguous": []}
    for key in sorted(source.keys() | stored.keys()):
        incoming, existing = source[key], stored[key]
        if len(incoming) > 1 or len(existing) > 1:
            plan["ambiguous"].append({
                "normalized_filepath": key,
                "xml_records": [{"filepath": r["filepath"], "play_count": r["play_count"]} for r in incoming],
                "stored_versions": [{"id": v.id, "filepath": v.filepath, "play_count": v.play_count} for v in existing],
            })
            continue
        old = existing[0] if existing else None
        record = incoming[0] if incoming else None
        item = {"normalized_filepath": key, "version_id": old.id if old else None,
                "filepath": record["filepath"] if record else old.filepath,
                "stored_filepath": old.filepath if old else None,
                "old_play_count": old.play_count if old else 0,
                "new_play_count": record["play_count"] if record else None,
                "difference": record["play_count"] - (old.play_count if old else 0) if record else None}
        if record is None:
            plan["missing"].append(item)
        elif old is None:
            if record["play_count"] > 0:
                metadata = resolve_import_metadata(record, corrections)
                item["metadata"] = metadata
                item["resolvable"] = bool(metadata["artist"] and metadata["title"])
                plan["newly_played"].append(item)
        else:
            if key not in explicit_counts:
                raise VirtualDJSourceError(f"Source lacks PlayCount for existing version: {old.filepath}")
            category = "increased" if item["difference"] > 0 else "decreased" if item["difference"] < 0 else "unchanged"
            plan[category].append(item)
    return plan
