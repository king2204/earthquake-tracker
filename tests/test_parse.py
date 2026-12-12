import copy
import logging
from datetime import UTC, datetime

import pytest

from quake.parse import ms_to_utc, parse_feature, parse_features, parse_ids


@pytest.fixture
def features(usgs_json) -> list[dict]:
    return usgs_json("query_page.json")["features"]


def test_ms_to_utc_is_exact_and_timezone_aware() -> None:
    assert ms_to_utc(1793492844589) == datetime(2026, 11, 1, 0, 27, 24, 589000, tzinfo=UTC)
    assert ms_to_utc(1793492844589).tzinfo is UTC


def test_ms_to_utc_handles_events_before_1970() -> None:
    assert ms_to_utc(-2010394059000) == datetime(1906, 4, 18, 13, 12, 21, tzinfo=UTC)


@pytest.mark.parametrize(
    ("ids", "preferred", "expected"),
    [
        (",us7000tupl,usauto7000tupl,attntneh,", "us7000tupl", ("us7000tupl", "usauto7000tupl", "attntneh")),
        (
            ",av94479133,aka2026vpnonl,us7000tv0f,",
            "us7000tv0f",
            ("us7000tv0f", "av94479133", "aka2026vpnonl"),
        ),
        (",a,b,a,,b,", "b", ("b", "a")),
        (None, "us1", ("us1",)),
        ("", "us1", ("us1",)),
    ],
)
def test_parse_ids(ids: str | None, preferred: str, expected: tuple[str, ...]) -> None:
    assert parse_ids(ids, preferred) == expected


def test_parse_feature_maps_every_field(features: list[dict]) -> None:
    quake = parse_feature(features[0])

    assert quake.id == "us7000tv0f"
    assert quake.ids == ("us7000tv0f", "av94479133", "aka2026vpnonl")
    assert quake.time == datetime(2026, 11, 1, 0, 27, 24, 589000, tzinfo=UTC)
    assert quake.updated == datetime(2026, 12, 2, 0, 27, 26, 506000, tzinfo=UTC)
    assert (quake.mag, quake.mag_type) == (2.5, "ml")
    assert quake.place == "57 km SW of Adak, Alaska"
    assert (quake.status, quake.type) == ("reviewed", "earthquake")
    assert quake.tsunami is False
    assert (quake.sig, quake.net, quake.alert, quake.felt) == (96, "us", None, None)
    assert (quake.lon, quake.lat, quake.depth_km) == (-177.1957, 51.4913, 10)
    assert quake.url == "https://earthquake.usgs.gov/earthquakes/eventpage/us7000tv0f"
    assert quake.title == "M 2.5 - 57 km SW of Adak, Alaska"
    assert quake.raw is None


def test_parse_feature_keeps_raw_only_when_asked(features: list[dict]) -> None:
    assert parse_feature(features[1], keep_raw=True).raw == features[1]
    assert parse_feature(features[1]).raw is None


def test_parse_feature_multi_id_event(usgs_json) -> None:
    quake = parse_feature(usgs_json("multi_id.json")["features"][0])

    assert quake.ids == ("us7000tupl", "usauto7000tupl", "attntneh")
    assert (quake.felt, quake.alert, quake.mag) == (0, "green", 6.0)


def test_parse_feature_deleted_event_with_nulls(usgs_json) -> None:
    quake = parse_feature(usgs_json("deleted_event.json")["features"][0])

    assert quake.status == "deleted"
    assert quake.mag == 1.59
    assert quake.place is None
    assert quake.mag_type is None


def test_parse_feature_tsunami_flag(features: list[dict]) -> None:
    feature = copy.deepcopy(features[0])
    feature["properties"]["tsunami"] = 1

    assert parse_feature(feature).tsunami is True


@pytest.mark.parametrize(
    ("lon", "expected"),
    [(180.5, -179.5), (-180.25, 179.75), (359.0, -1.0), (180.0, 180.0), (-180.0, -180.0), (100.5, 100.5)],
)
def test_parse_feature_wraps_longitude(features: list[dict], lon: float, expected: float) -> None:
    feature = copy.deepcopy(features[0])
    feature["geometry"]["coordinates"][0] = lon

    assert parse_feature(feature).lon == pytest.approx(expected)


def test_parse_feature_without_depth(features: list[dict]) -> None:
    feature = copy.deepcopy(features[0])
    feature["geometry"]["coordinates"] = [100.0, 15.0]

    assert parse_feature(feature).depth_km is None


def _break_latitude(f: dict) -> None:
    f["geometry"]["coordinates"][1] = 95.0


def _drop_geometry(f: dict) -> None:
    f["geometry"] = None


def _drop_time(f: dict) -> None:
    del f["properties"]["time"]


def _null_status(f: dict) -> None:
    f["properties"]["status"] = None


def _short_coordinates(f: dict) -> None:
    f["geometry"]["coordinates"] = [100.0]


def _text_updated(f: dict) -> None:
    f["properties"]["updated"] = "yesterday"


def _absurd_time(f: dict) -> None:
    f["properties"]["time"] = 10**20


def _ids_not_text(f: dict) -> None:
    f["properties"]["ids"] = ["us7000tv0f"]


@pytest.mark.parametrize(
    "corrupt",
    [
        _break_latitude,
        _drop_geometry,
        _drop_time,
        _null_status,
        _short_coordinates,
        _text_updated,
        _absurd_time,
        _ids_not_text,
    ],
)
def test_parse_feature_rejects_bad_data_with_value_error(features: list[dict], corrupt) -> None:
    feature = copy.deepcopy(features[0])
    corrupt(feature)

    with pytest.raises(ValueError):
        parse_feature(feature)


def test_parse_features_skips_and_reports_bad_features(
    features: list[dict], caplog: pytest.LogCaptureFixture
) -> None:
    bad = copy.deepcopy(features[1])
    bad["geometry"] = None

    with caplog.at_level(logging.WARNING, logger="quake.parse"):
        quakes, errors = parse_features([features[0], bad, features[2]], keep_raw=True)

    assert [q.id for q in quakes] == ["us7000tv0f", "us7000txc7"]
    assert all(q.raw is not None for q in quakes)
    assert [feature_id for feature_id, _ in errors] == ["us7000tulr"]
    assert "us7000tulr" in caplog.text
