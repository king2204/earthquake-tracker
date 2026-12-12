"""Turn USGS GeoJSON features into Quake objects."""

import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from quake.models import Quake

log = logging.getLogger(__name__)

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def ms_to_utc(ms: int) -> datetime:
    """Milliseconds since the epoch -> timezone-aware UTC datetime."""
    # Integer timedelta arithmetic: exact to the millisecond and fine for pre-1970 events.
    return EPOCH + timedelta(milliseconds=ms)


def parse_ids(ids: str | None, preferred: str) -> tuple[str, ...]:
    """',a,b,' -> ('a', 'b'). `preferred` is always first; no empty strings or duplicates."""
    return tuple(dict.fromkeys([preferred, *(i for i in (ids or "").split(",") if i)]))


def parse_feature(feature: dict[str, Any], *, keep_raw: bool = False) -> Quake:
    """Validate one feature. Longitude outside [-180, 180] is wrapped; tsunami 0/1 -> bool;
    missing optional properties -> None. Raises ValueError (pydantic ValidationError) on bad data."""
    try:
        props = feature["properties"]
        coords = feature["geometry"]["coordinates"]
        core = {
            "id": feature["id"],
            "ids": parse_ids(props.get("ids"), feature["id"]),
            "time": ms_to_utc(props["time"]),
            "updated": ms_to_utc(props["updated"]),
            "lon": _wrap_lon(coords[0]),
            "lat": coords[1],
            "depth_km": coords[2] if len(coords) > 2 else None,
        }
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
        raise ValueError(f"missing or malformed field: {exc!r}") from exc
    return Quake(
        **core,
        mag=props.get("mag"),
        mag_type=props.get("magType"),
        place=props.get("place"),
        status=props.get("status"),
        type=props.get("type"),
        tsunami=bool(props.get("tsunami")),
        sig=props.get("sig"),
        net=props.get("net"),
        alert=props.get("alert"),
        felt=props.get("felt"),
        url=props.get("url"),
        title=props.get("title"),
        raw=feature if keep_raw else None,
    )


def parse_features(
    features: Iterable[dict[str, Any]], *, keep_raw: bool = False
) -> tuple[list[Quake], list[tuple[str, str]]]:
    """Parse many features. Returns (quakes, errors) where errors are (feature id, message);
    bad features are logged as warnings and skipped, never silently dropped."""
    quakes: list[Quake] = []
    errors: list[tuple[str, str]] = []
    for feature in features:
        try:
            quakes.append(parse_feature(feature, keep_raw=keep_raw))
        except ValueError as exc:
            feature_id = str(feature.get("id"))
            log.warning("skipping bad USGS feature %s: %s", feature_id, exc)
            errors.append((feature_id, str(exc)))
    return quakes, errors


def _wrap_lon(lon: float) -> float:
    """Some networks report longitudes slightly past +-180; bring them back into range."""
    if -180 <= lon <= 180:
        return lon
    return (lon + 180) % 360 - 180
