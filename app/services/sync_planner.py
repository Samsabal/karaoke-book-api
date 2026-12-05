"""Read-only VirtualDJ comparison; missing paths imply no deletion or move."""
from collections import defaultdict
from pathlib import PureWindowsPath
from math import isfinite
import xml.etree.ElementTree as ET

from sqlmodel import Session, select

from app.api.catalog import normalize_folder_path
from app.models.song_version import SongVersion
from app.services.corrections import load_corrections
from app.services.importer import read_virtualdj_database, resolve_import_metadata
from app.services.virtualdj_source import read_xml_snapshot, VirtualDJSourceError


def _path_key(filepath: str) -> str:
    normalized = normalize_folder_path(filepath)
    if not PureWindowsPath(normalized).name or filepath.strip().endswith(("\\", "/")):
        raise ValueError("A physical filepath is required")
    return normalized.casefold()


def _move_evidence(version, record):
    """Filename matches need no conflicting known size/duration.

    Renames require both equal positive filesize and duration within one second.
    These are review hints, never identity proofs; absent/zero values add no evidence.
    """
    evidence = []
    if (version.filename or PureWindowsPath(version.filepath).name).casefold() == record["filename"].casefold():
        evidence.append("filename")
    old_size, new_size = version.filesize, record.get("filesize")
    if old_size and new_size and old_size > 0 and new_size > 0:
        if old_size != new_size:
            return []
        evidence.append("filesize")
    old_duration, new_duration = version.duration_seconds, record.get("duration_seconds")
    if (old_duration and new_duration and old_duration > 0 and new_duration > 0
            and isfinite(old_duration) and isfinite(new_duration)):
        if abs(old_duration - new_duration) > 1:
            return []
        evidence.append("duration")
    return evidence if "filename" in evidence or {"filesize", "duration"}.issubset(evidence) else []


def _add_move_candidates(plan, source, stored):
    new = {key: records[0] for key, records in source.items() if not stored.get(key) and len(records) == 1}
    by_name, by_size = defaultdict(set), defaultdict(set)
    for key, record in new.items():
        by_name[record["filename"].casefold()].add(key)
        if record.get("filesize"):
            by_size[record["filesize"]].add(key)
    links, old_counts, new_counts = [], defaultdict(int), defaultdict(int)
    for missing in plan["missing"]:
        version = stored[missing["normalized_filepath"]][0]
        name = (version.filename or PureWindowsPath(version.filepath).name).casefold()
        keys = by_name[name] | by_size[version.filesize]
        for key in sorted(keys):
            evidence = _move_evidence(version, new[key])
            if not evidence:
                continue
            links.append({"version_id": version.id, "old_filepath": version.filepath,
                          "new_filepath": new[key]["filepath"], "normalized_filepath": key,
                          "old_play_count": version.play_count, "new_play_count": new[key]["play_count"],
                          "evidence": evidence, "status": "candidate"})
            old_counts[version.id] += 1
            new_counts[key] += 1
    plan["potential_moves"] = []
    plan["ambiguous_moves"] = []
    for link in links:
        category = "ambiguous_moves" if old_counts[link["version_id"]] > 1 or new_counts[link["normalized_filepath"]] > 1 else "potential_moves"
        plan[category].append(link)


def _read_source(snapshot=None):
    """Check structure/counts and reject a source that changes during parsing.

    Missing PlayCount is valid for new, unplayed XML records (importer default),
    but cannot safely establish a changed count for an existing version.
    """
    snapshot = snapshot or read_xml_snapshot()
    path = snapshot.path
    try:
        root = snapshot.root()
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
        records = read_virtualdj_database(snapshot)
        if [(r.get("filepath"), r.get("play_count")) for r in records] != expected:
            raise ValueError("Incomplete source parsing")
        if read_xml_snapshot(path) != snapshot:
            raise ValueError("Source changed during reading; retry with a stable XML snapshot")
        return path, records, explicit_counts
    except (OSError, ET.ParseError, ValueError) as error:
        raise VirtualDJSourceError(f"Cannot plan synchronization from {path}: {error}") from error


def plan_virtualdj_sync(session: Session, snapshot=None) -> dict:
    """Compare a validated XML snapshot to VirtualDJ versions without mutation.

    Ambiguous paths are reported separately and excluded from all actionable
    categories. Missing paths have no new count/delta: absence is not zero plays.
    Move hints are separate from base categories, so reconciliation is unchanged.
    No confirmed identity inference, metadata update, deletion, or visibility filtering.
    """
    snapshot = snapshot or read_xml_snapshot()
    path, records, explicit_counts = _read_source(snapshot)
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

    plan = {"source_path": str(path), "source_snapshot": snapshot.fingerprint(), "newly_played": [], "increased": [],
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
    _add_move_candidates(plan, source, stored)
    return plan
