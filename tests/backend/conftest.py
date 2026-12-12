"""Keep the complete backend suite isolated from saved production settings."""
import pytest

from app.services import corrections
from app.api import catalog
from app.services import writer_coordination


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, tmp_path_factory, monkeypatch):
    monkeypatch.setattr(writer_coordination, "WRITER_LOCK_PATH", tmp_path_factory.mktemp("writer-locks") / "writer.lock")
    settings = tmp_path_factory.mktemp("configuration")
    monkeypatch.setattr(corrections, "CORRECTIONS_FILE", settings / "manual_corrections.json")
    monkeypatch.setattr(catalog, "VISIBILITY_FILE", settings / "catalog_visibility.json")
    corrections.CORRECTIONS_FILE.write_text('{}', encoding='utf-8')
    catalog.VISIBILITY_FILE.write_text('{"excluded_folders": [], "version_overrides": {}}', encoding='utf-8')
