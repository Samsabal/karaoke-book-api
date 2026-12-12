"""Explicit, non-overwriting initialization for new installations only."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from app.api import catalog
from app.services import corrections
from app.services.configuration import ConfigurationError
from app.services.writer_coordination import catalog_writer


def initialize_configuration(*, confirm):
    if confirm != "INITIALIZE":
        raise ConfigurationError("New-installation initialization requires --confirm INITIALIZE")
    with catalog_writer():
        documents = [(Path(corrections.CORRECTIONS_FILE), {}, corrections.load_corrections),
                     (Path(catalog.VISIBILITY_FILE), {"excluded_folders": [], "version_overrides": {}},
                      lambda _: catalog._load_settings())]
        missing = []
        for path, data, validate in documents:
            if path.exists() or path.is_symlink():
                validate(path)  # Never reset invalid or existing settings.
            else:
                missing.append((path, data))
        staged, created = [], []
        try:
            for path, data in missing:
                path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                                 suffix=".init.tmp", delete=False) as file:
                    temporary = Path(file.name)
                    staged.append((temporary, path))
                    json.dump(data, file, indent=2)
                    file.write("\n")
                    file.flush()
                    os.fsync(file.fileno())
            for temporary, path in staged:
                # Atomic publication without replacing an existing configuration.
                os.link(temporary, path)
                created.append(path)
            return [str(path) for path in created]
        except Exception:
            for path in reversed(created):
                path.unlink()
            raise
        finally:
            for temporary, _ in staged:
                temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Initialize empty settings for a NEW installation")
    parser.add_argument("command", choices=["init"])
    parser.add_argument("--confirm")
    args = parser.parse_args(argv)
    try:
        created = initialize_configuration(confirm=args.confirm)
        print("Initialized: " + ", ".join(created) if created else "Existing valid configuration preserved")
        return 0
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
