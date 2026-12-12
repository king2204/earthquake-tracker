import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest

from quake.alerts import find_candidates, run_alerts
from quake.config import Settings
from quake.models import AlertEvent
from quake.notify import NotifyError, format_text

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
# Due north of Bangkok; distances measured with PostGIS st_distance (geography, spheroid).
INSIDE = {"lat": 22.70, "lon": 100.5018}  # 989.9 km
OUTSIDE = {"lat": 22.90, "lon": 100.5018}  # 1,012.1 km


class FakeNotifier:
    """Records what it sends; raises NotifyError for the event ids in `fail_ids`."""

    def __init__(self, channel: str, fail_ids: frozenset[str] = frozenset()) -> None:
        self.channel = channel
        self.fail_ids = fail_ids
        self.sent: list[str] = []

    def send(self, event: AlertEvent) -> None:
        if event.event_id in self.fail_ids:
            raise NotifyError("channel is down")
        self.sent.append(event.event_id)


def candidate_ids(conn: psycopg.Connection, settings: Settings, channel: str = "discord") -> list[str]:
    return [event.event_id for event in find_candidates(conn, settings, channel, NOW)]


def alert_log(conn: psycopg.Connection) -> set[tuple[str, str]]:
    return set(conn.execute("select event_id, channel from alert_log").fetchall())


def test_candidate_fields_come_from_postgis(
    conn: psycopg.Connection, settings: Settings, insert_quake: Callable[..., str]
) -> None:
    insert_quake("later", time=NOW - HOUR, **INSIDE)
    insert_quake("earlier", time=NOW - 2 * HOUR, mag=5.2, lat=16.0, lon=100.5, depth_km=None, tsunami=True)

    events = find_candidates(conn, settings, "discord", NOW)

    assert [e.event_id for e in events] == ["earlier", "later"]  # ordered by time
    earlier = events[0]
    assert earlier.mag == 5.2
    assert earlier.lat == pytest.approx(16.0) and earlier.lon == pytest.approx(100.5)
    assert earlier.distance_km == pytest.approx(248.26, abs=0.01)
    assert earlier.depth_km is None and earlier.tsunami is True
    assert earlier.time == NOW - 2 * HOUR
    assert events[1].distance_km == pytest.approx(989.93, abs=0.01)


def test_radius_includes_inside_and_excludes_outside(
    conn: psycopg.Connection, settings: Settings, insert_quake: Callable[..., str]
) -> None:
    insert_quake("inside", time=NOW - HOUR, **INSIDE)
    insert_quake("outside", time=NOW - HOUR, **OUTSIDE)
    (outside_km,) = conn.execute(
        """
        select st_distance(geom, st_setsrid(st_makepoint(100.5018, 13.7563), 4326)::geography) / 1000
        from earthquakes where event_id = 'outside'
        """
    ).fetchone()

    assert candidate_ids(conn, settings.model_copy(update={"alert_radius_km": 1000.0})) == ["inside"]
    assert 1000 < outside_km < 1013
    assert candidate_ids(conn, settings.model_copy(update={"alert_radius_km": 1013.0})) == [
        "inside",
        "outside",
    ]


def test_only_quakes_from_the_last_24_hours(
    conn: psycopg.Connection, settings: Settings, insert_quake: Callable[..., str]
) -> None:
    insert_quake("23h_old", time=NOW - 23 * HOUR, **INSIDE)
    insert_quake("25h_old", time=NOW - 25 * HOUR, **INSIDE)
    insert_quake("after_now", time=NOW + HOUR, **INSIDE)

    assert candidate_ids(conn, settings) == ["23h_old"]


def test_magnitude_threshold(
    conn: psycopg.Connection, settings: Settings, insert_quake: Callable[..., str]
) -> None:
    insert_quake("m4.9", time=NOW - HOUR, mag=4.9, **INSIDE)
    insert_quake("m5.0", time=NOW - HOUR, mag=5.0, **INSIDE)

    assert candidate_ids(conn, settings) == ["m5.0"]


def test_deleted_and_non_earthquake_events_are_excluded(
    conn: psycopg.Connection, settings: Settings, insert_quake: Callable[..., str]
) -> None:
    insert_quake("automatic", time=NOW - HOUR, status="automatic", **INSIDE)
    insert_quake("deleted", time=NOW - HOUR, status="deleted", **INSIDE)
    insert_quake("explosion", time=NOW - HOUR, type="explosion", **INSIDE)

    assert candidate_ids(conn, settings) == ["automatic"]


def test_dedupe_is_per_channel_and_a_second_run_sends_nothing(
    conn: psycopg.Connection, settings: Settings, insert_quake: Callable[..., str]
) -> None:
    insert_quake("a", time=NOW - 2 * HOUR, mag=5.4, **INSIDE)
    insert_quake("b", time=NOW - HOUR, **INSIDE)
    conn.execute("insert into alert_log (event_id, channel, mag) values ('a', 'discord', 5.4)")
    discord, line = FakeNotifier("discord"), FakeNotifier("line")

    report = run_alerts(conn, settings, [discord, line], now=NOW)

    assert discord.sent == ["b"]
    assert line.sent == ["a", "b"]  # discord's earlier alert does not block line
    assert report.candidates == {"discord": 1, "line": 2}
    assert report.sent == {"discord": 1, "line": 2}
    assert report.failed == {"discord": 0, "line": 0}
    assert alert_log(conn) == {("a", "discord"), ("b", "discord"), ("a", "line"), ("b", "line")}
    assert conn.execute("select mag from alert_log where event_id = 'a' and channel = 'line'").fetchone() == (
        Decimal("5.40"),
    )

    again = run_alerts(conn, settings, [discord, line], now=NOW)

    assert again.candidates == {"discord": 0, "line": 0}
    assert again.sent == {"discord": 0, "line": 0}
    assert discord.sent == ["b"] and line.sent == ["a", "b"]


def test_failed_send_is_counted_not_recorded_and_later_alerts_still_go_out(
    conn: psycopg.Connection,
    settings: Settings,
    insert_quake: Callable[..., str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    insert_quake("first", time=NOW - 2 * HOUR, **INSIDE)
    insert_quake("second", time=NOW - HOUR, **INSIDE)
    discord = FakeNotifier("discord", fail_ids=frozenset({"first"}))

    with caplog.at_level(logging.ERROR, logger="quake.alerts"):
        report = run_alerts(conn, settings, [discord], now=NOW)

    assert discord.sent == ["second"]
    assert report.sent == {"discord": 1} and report.failed == {"discord": 1}
    assert alert_log(conn) == {("second", "discord")}
    assert "discord alert for first failed: channel is down" in caplog.text
    assert candidate_ids(conn, settings) == ["first"]  # the next run tries it again


def test_dry_run_sends_and_writes_nothing(
    conn: psycopg.Connection,
    settings: Settings,
    insert_quake: Callable[..., str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    insert_quake("big", time=NOW - HOUR, **INSIDE)
    discord, line = FakeNotifier("discord"), FakeNotifier("line")

    with caplog.at_level(logging.INFO, logger="quake.alerts"):
        report = run_alerts(conn, settings, [discord, line], now=NOW, dry_run=True)

    assert discord.sent == [] and line.sent == []
    assert alert_log(conn) == set()
    assert report.candidates == {"discord": 1, "line": 1}
    assert report.sent == {"discord": 0, "line": 0} and report.failed == {"discord": 0, "line": 0}
    assert "would send discord alert for big" in caplog.text
    assert "would send line alert for big" in caplog.text


def test_now_defaults_to_the_current_time(
    conn: psycopg.Connection, settings: Settings, insert_quake: Callable[..., str]
) -> None:
    insert_quake("recent", time=datetime.now(UTC) - HOUR, **INSIDE)
    discord = FakeNotifier("discord")

    run_alerts(conn, settings, [discord])

    assert discord.sent == ["recent"]


def make_event(**changes) -> AlertEvent:
    fields = {
        "event_id": "us7000abcd",
        "preferred_id": "us7000pref",
        "time": datetime(2026, 12, 12, 7, 3, 41, tzinfo=UTC),
        "mag": 5.6,
        "mag_type": "mww",
        "place": "52 km NNE of Mandalay, Myanmar",
        "depth_km": 10.0,
        "lat": 22.43,
        "lon": 96.3,
        "distance_km": 612.4,
        "tsunami": False,
        "url": "https://earthquake.usgs.gov/earthquakes/eventpage/us7000abcd",
    }
    return AlertEvent(**(fields | changes))


def test_format_text() -> None:
    assert format_text(make_event()) == (
        "M5.6 earthquake — 52 km NNE of Mandalay, Myanmar\n"
        "612 km from Bangkok · depth 10 km\n"
        "2026-12-12 14:03 Thai time (UTC+7)\n"
        "https://earthquake.usgs.gov/earthquakes/eventpage/us7000abcd"
    )


def test_format_text_links_the_preferred_id_when_url_is_missing() -> None:
    assert format_text(make_event(url=None)).endswith("/earthquakes/eventpage/us7000pref")


def test_format_text_with_tsunami_flag_and_unknown_place_and_depth() -> None:
    text = format_text(make_event(place=None, depth_km=None, tsunami=True, lat=-3.5, lon=-80.25))

    assert text.splitlines() == [
        "M5.6 earthquake — 3.50°S 80.25°W",
        "USGS tsunami flag is set: check official tsunami warnings",
        "612 km from Bangkok · depth unknown",
        "2026-12-12 14:03 Thai time (UTC+7)",
        "https://earthquake.usgs.gov/earthquakes/eventpage/us7000abcd",
    ]
