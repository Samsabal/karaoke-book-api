"""Read-only visibility evaluation, independent of catalog queries/importing."""
from collections.abc import Iterable

from app.api import catalog as visibility_settings


class CatalogVisibilityEvaluator:
    """Create once per evaluation batch to use one validated settings snapshot.

    Errors reading/validating configuration propagate to the caller. No files,
    database records, or input versions are modified by this evaluator.
    """

    def __init__(self):
        data = visibility_settings._load_settings()
        folders = visibility_settings.CatalogVisibility(
            excluded_folders=data.get("excluded_folders", [])
        ).excluded_folders
        overrides = visibility_settings.VersionOverrides(
            version_overrides=data.get("version_overrides", {})
        ).version_overrides
        self._excluded_prefixes = tuple(path.casefold().rstrip("\\") + "\\" for path in folders)
        self._overrides = {path.casefold(): state for path, state in overrides.items()}

    def is_version_visible(self, filepath: str) -> bool:
        """An explicit version override wins over all ancestor folder settings."""
        path = visibility_settings.normalize_folder_path(filepath).casefold()
        override = self._overrides.get(path)
        if override is not None:
            return override == "include"
        return not path.startswith(self._excluded_prefixes)

    def is_song_visible(self, version_filepaths: Iterable[str]) -> bool:
        """Evaluate a logical Song from its physical version filepaths.

        A Song without physical versions is not visible.
        """
        return any(self.is_version_visible(path) for path in version_filepaths)
