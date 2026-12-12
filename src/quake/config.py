"""Settings read from environment variables or a local .env file."""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All pipeline settings. Build one with load_settings() at the start of a command."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: SecretStr

    discord_webhook_url: SecretStr | None = None
    line_channel_access_token: SecretStr | None = None
    line_user_id: str | None = None

    min_magnitude: float = 2.5  # catalog scope
    alert_min_magnitude: float = 5.0
    # 1,000 km would have missed the 2025-03-28 M7.7 that shook Bangkok from 1,034 km away.
    alert_radius_km: float = 1500.0
    alert_center_lat: float = 13.7563  # Bangkok
    alert_center_lon: float = 100.5018
    alert_window_hours: int = 24  # only quakes this recent can alert, so a backfill never alerts

    usgs_base_url: str = "https://earthquake.usgs.gov/fdsnws/event/1"
    user_agent: str = "earthquake-tracker/0.1 (+https://github.com/king2204/earthquake-tracker)"


def load_settings() -> Settings:
    """Read settings now (never at import time, so tests control the environment)."""
    return Settings()
