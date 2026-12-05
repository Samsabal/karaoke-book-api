"""Coordinated backup sets and explicitly confirmed offline restoration.

    Multi-file replacement is recoverable on ordinary failures, not atomic across
    process/power loss. Immutable safety sets support manual interrupted recovery.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from uuid import uuid4

from app.api import catalog
from app.services import corrections
from app.services.database_path import get_database_path, PROJECT_ROOT
from app.services.writer_coordination import catalog_writer

FILES = {"database": "karaoke.db", "corrections": "manual_corrections.json",
         "visibility": "catalog_visibility.json"}
DEFAULT_BACKUP_DIRECTORY = PROJECT_ROOT / "backups"


class BackupError(RuntimeError):
    pass


def _targets():
    paths = {"database": get_database_path(), "corrections": Path(corrections.CORRECTIONS_FILE).resolve(),
             "visibility": Path(catalog.VISIBILITY_FILE).resolve()}
    if len(set(paths.values())) != len(paths):
        raise BackupError("Database and JSON configuration paths must be distinct")
    return paths


def _readonly_database(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def _check_file(role, path):
    if role == "database":
        connection = _readonly_database(path)
        try:
            if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise BackupError("SQLite integrity check failed")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise BackupError("SQLite foreign key check failed")
        finally:
            connection.close()
    elif role == "corrections":
        corrections.load_corrections(path)
    else:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise BackupError("Visibility settings must be an object")
        catalog.CatalogVisibility(excluded_folders=data.get("excluded_folders", []))
        overrides = catalog.VersionOverrides(version_overrides=data.get("version_overrides", {}))
        if "inherit" in overrides.version_overrides.values():
            raise BackupError("Stored inherited overrides are invalid")


def _write_new(path, data):
    with path.open("xb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _new_set_name():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ") + "-" + uuid4().hex[:8]


def _create_backup(directory, *, safety=False):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    result = directory / _new_set_name()
    result.mkdir(mode=0o700)  # Deliberately never reuse/overwrite a set.
    manifest = {"format_version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
                "purpose": "pre_restore" if safety else "manual", "files": {}}
    try:
        for role, source in _targets().items():
            filename = FILES[role]
            entry = {"filename": filename, "original_path": str(source), "present": source.exists()}
            manifest["files"][role] = entry
            if not entry["present"]:
                continue
            destination = result / filename
            if role == "database":
                try:
                    connection = _readonly_database(source)
                    try:
                        copy = sqlite3.connect(str(destination))
                        try:
                            connection.backup(copy)
                            copy.execute("PRAGMA journal_mode=DELETE")
                        finally:
                            copy.close()
                    finally:
                        connection.close()
                except sqlite3.Error:
                    if not safety:
                        raise
                    # Preserve corrupt pre-restore data for forensic/manual recovery.
                    destination.write_bytes(source.read_bytes())
            else:
                _write_new(destination, source.read_bytes())
            try:
                _check_file(role, destination)
                entry["integrity"] = "ok"
            except (OSError, ValueError, sqlite3.Error, BackupError) as error:
                if not safety:
                    raise
                entry["integrity"] = "invalid"
                entry["integrity_error"] = str(error)
            entry.update(size_bytes=destination.stat().st_size, sha256=_sha(destination))
            with destination.open("r+b") as file:
                os.fsync(file.fileno())
        encoded = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        _write_new(result / "manifest.json", encoded)
        _write_new(result / "manifest.sha256", hashlib.sha256(encoded).hexdigest().encode("ascii"))
        return result
    except Exception as error:
        raise BackupError(f"Backup failed; incomplete set retained at {result}: {error}") from error


def create_backup(directory=None):
    with catalog_writer():
        return _create_backup(directory or DEFAULT_BACKUP_DIRECTORY)


def validate_backup(backup_set):
    """Reject corrupt, incomplete, untrusted-path or unsupported backup sets."""
    root = Path(backup_set).resolve()
    try:
        manifest_path = root / "manifest.json"
        checksum_path = root / "manifest.sha256"
        if manifest_path.is_symlink() or checksum_path.is_symlink():
            raise BackupError("Backup manifests must not be symlinks")
        raw = manifest_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != checksum_path.read_text(encoding="ascii").strip():
            raise BackupError("Manifest checksum mismatch")
        manifest = json.loads(raw)
        if manifest.get("format_version") != 1 or set(manifest["files"]) != set(FILES):
            raise BackupError("Invalid backup manifest")
        for role, filename in FILES.items():
            entry = manifest["files"][role]
            file = root / filename
            if entry["filename"] != filename or type(entry["present"]) is not bool or file.is_symlink():
                raise BackupError("Invalid backup file declaration")
            if not entry["present"]:
                if file.exists():
                    raise BackupError("Unexpected file declared missing")
                continue
            if (entry.get("integrity") != "ok" or file.stat().st_size != entry["size_bytes"]
                    or _sha(file) != entry["sha256"]):
                raise BackupError(f"Backup integrity mismatch: {filename}")
            _check_file(role, file)
        return manifest
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as error:
        raise BackupError(f"Cannot validate backup {root}: {error}") from error


def _offline_check(database):
    if any(Path(str(database) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise BackupError("SQLite sidecar files exist; stop/checkpoint all clients before offline restoration")
    if database.exists():
        # Refuse active transactions. Idle clients must also be stopped by the operator.
        connection = sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=0)
        try:
            connection.execute("BEGIN EXCLUSIVE")
            connection.rollback()
        except sqlite3.DatabaseError as error:
            if "locked" in str(error).lower() or "busy" in str(error).lower():
                raise BackupError("SQLite is in use; stop all clients before restoring") from error
            # A corrupt current database can still be replaced after a forensic safety copy.
        finally:
            connection.close()


def _stage(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".restore.tmp", delete=False) as file:
            name = Path(file.name)
            with source.open("rb") as original:
                shutil.copyfileobj(original, file)
            file.flush()
            os.fsync(file.fileno())
        return name
    except Exception:
        if name is not None:
            name.unlink(missing_ok=True)
        raise


def restore_backup(backup_set, *, confirm, offline=False, safety_directory=None):
    if confirm != "RESTORE" or not offline:
        raise BackupError("Restoration requires --offline and --confirm RESTORE after stopping every client")
    root = Path(backup_set).resolve()
    safety_parent = Path(safety_directory or DEFAULT_BACKUP_DIRECTORY).resolve()
    targets = _targets()
    if any(root == target.parent or root in target.parents for target in targets.values()) or root == safety_parent or root in safety_parent.parents:
        raise BackupError("Restore targets and safety backups must be outside the selected backup set")
    with catalog_writer():
        manifest = validate_backup(root)
        _offline_check(targets["database"])
        safety = _create_backup(safety_parent, safety=True)
        previous = json.loads((safety / "manifest.json").read_bytes())
        staged, changed = {}, []
        try:
            for role, target in targets.items():
                if manifest["files"][role]["present"]:
                    staged[role] = _stage(root / FILES[role], target)
                    if _sha(staged[role]) != manifest["files"][role]["sha256"]:
                        raise BackupError("Backup changed while preparing restoration")
                    _check_file(role, staged[role])
            for role, target in targets.items():
                if role in staged:
                    os.replace(staged[role], target)
                else:
                    target.unlink(missing_ok=True)
                changed.append(role)
            for role, target in targets.items():
                entry = manifest["files"][role]
                if target.exists() != entry["present"] or (entry["present"] and _sha(target) != entry["sha256"]):
                    raise BackupError("Restored file verification failed")
            return {"restored_from": str(root), "safety_backup": str(safety)}
        except Exception as error:
            failures = []
            for role in reversed(changed):
                try:
                    if previous["files"][role]["present"]:
                        recovery = _stage(safety / FILES[role], targets[role])
                        try:
                            os.replace(recovery, targets[role])
                        finally:
                            recovery.unlink(missing_ok=True)
                    else:
                        targets[role].unlink(missing_ok=True)
                except Exception as recovery_error:
                    failures.append(f"{role}: {recovery_error}")
            detail = "rollback failed: " + "; ".join(failures) if failures else "previous data restored"
            raise BackupError(f"Restore failed; {detail}. Safety backup: {safety}") from error
        finally:
            for temporary in staged.values():
                temporary.unlink(missing_ok=True)
