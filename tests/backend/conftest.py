"""Keep the complete backend suite isolated from saved production settings."""
import pytest

from app.services import corrections
from app.api import catalog
from app.services import writer_coordination


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, tmp_path_factory, monkeypatch):
    monkeypatch.setattr(writer_coordination, "WRITER_LOCK_PATH", tmp_path_factory.mktemp("writer-locks") / "writer.lock")
    monkeypatch.setattr(corrections, "CORRECTIONS_FILE", tmp_path / "manual_corrections.json")
    monkeypatch.setattr(catalog, "VISIBILITY_FILE", tmp_path / "catalog_visibility.json")
