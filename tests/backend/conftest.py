"""Keep the complete backend suite isolated from saved production settings."""
import pytest

from app.services import corrections
from app.api import catalog


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(corrections, "CORRECTIONS_FILE", tmp_path / "manual_corrections.json")
    monkeypatch.setattr(catalog, "VISIBILITY_FILE", tmp_path / "catalog_visibility.json")
