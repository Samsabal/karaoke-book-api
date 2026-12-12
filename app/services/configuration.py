"""Configuration failures must never be treated as intentional empty settings."""

RECOVERY_GUIDANCE = (
    "Restore a verified backup with python -m app.backup restore (offline). "
    "For a new installation only, run python -m app.configuration init --confirm INITIALIZE."
)


class ConfigurationError(ValueError):
    pass
