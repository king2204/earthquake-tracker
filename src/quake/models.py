"""The parsed shape of one USGS event."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class Quake(BaseModel):
    """One USGS GeoJSON feature, validated. Times are timezone-aware UTC."""

    model_config = ConfigDict(frozen=True)

    id: str  # USGS preferred id at fetch time
    ids: tuple[str, ...]  # every associated id, always including `id`
    time: datetime
    updated: datetime
    mag: float | None
    mag_type: str | None
    place: str | None
    status: str  # automatic | reviewed | deleted
    type: str  # earthquake | explosion | quarry blast | ...
    tsunami: bool
    sig: int | None
    net: str | None
    alert: str | None
    felt: int | None
    lon: float = Field(ge=-180, le=180)
    lat: float = Field(ge=-90, le=90)
    depth_km: float | None
    url: str | None
    title: str | None
    raw: dict[str, Any] | None = Field(default=None, repr=False)  # original feature, kept for raw_events


class AlertEvent(BaseModel):
    """A stored quake that qualifies for an alert, with its distance from the alert center."""

    model_config = ConfigDict(frozen=True)

    event_id: str  # canonical id (alert_log key)
    preferred_id: str
    time: datetime
    mag: float
    mag_type: str | None
    place: str | None
    depth_km: float | None
    lat: float
    lon: float
    distance_km: float
    tsunami: bool
    url: str | None
