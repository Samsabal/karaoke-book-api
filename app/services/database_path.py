"""SQLite file location shared by the application and maintenance commands."""
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def get_database_path() -> Path:
    path = Path(os.environ.get("KARAOKE_DB_PATH") or "karaoke.db").expanduser()
    return (path if path.is_absolute() else PROJECT_ROOT / path).resolve()
