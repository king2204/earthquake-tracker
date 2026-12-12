"""Turn USGS GeoJSON features into Quake objects."""

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from quake.models import Quake


def ms_to_utc(ms: int) -> datetime:
    """Milliseconds since the epoch -> timezone-aware UTC datetime."""
    raise NotImplementedError


def parse_ids(ids: str | None, preferred: str) -> tuple[str, ...]:
    """',a,b,' -> ('a', 'b'). `preferred` is always first; no empty strings or duplicates."""
    raise NotImplementedError


def parse_feature(feature: dict[str, Any], *, keep_raw: bool = False) -> Quake:
    """Validate one feature. Longitude outside [-180, 180] is wrapped; tsunami 0/1 -> bool;
    missing optional properties -> None. Raises ValueError (pydantic ValidationError) on bad data."""
    raise NotImplementedError


def parse_features(
    features: Iterable[dict[str, Any]], *, keep_raw: bool = False
) -> tuple[list[Quake], list[tuple[str, str]]]:
    """Parse many features. Returns (quakes, errors) where errors are (feature id, message);
    bad features are logged as warnings and skipped, never silently dropped."""
    raise NotImplementedError
