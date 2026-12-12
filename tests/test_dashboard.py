"""Dashboard: the SQL in dashboard/queries.py against PostGIS, and the Streamlit page through AppTest.

AppTest runs app.py in this process, but the page opens its own database connection and cannot see the
uncommitted rows of the `conn` fixture, so the page tests replace the query layer with canned frames.
"""

import contextlib
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest
from streamlit.testing.v1.util import patch_config_options

DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
APP = DASHBOARD / "app.py"
# Like `streamlit run dashboard/app.py`: then app.py and these tests share one `queries` module.
sys.path.insert(0, str(DASHBOARD))

import queries  # noqa: E402


def ago(**delta: float) -> datetime:
    return datetime.now(UTC) - timedelta(**delta)


def add_run(conn: psycopg.Connection, mode: str, status: str, started: datetime, **columns: Any) -> None:
    conn.execute(
        "insert into ingest_runs (mode, status, started_at, finished_at, fetched, error)"
        " values (%(mode)s, %(status)s, %(started)s, %(finished)s, %(fetched)s, %(error)s)",
        {"mode": mode, "status": status, "started": started, "finished": None, "fetched": 0, "error": None}
        | columns,
    )


# --- queries.py ----------------------------------------------------------------------------------------


def test_connect_puts_the_postgis_schema_on_the_search_path(database_url: str) -> None:
    with queries.connect(database_url) as conn:
        assert conn.execute("show search_path").fetchone() == ("public, extensions",)


def test_kpis_count_by_window_and_pick_the_largest_recent_quake(
    conn: psycopg.Connection, insert_quake
) -> None:
    insert_quake("today", time=ago(hours=2), mag=4.0)
    insert_quake("this_week", time=ago(days=3), mag=6.1, place="Big one")
    insert_quake("last_month", time=ago(days=10), mag=7.0)
    hourly_done = datetime(2026, 12, 12, 8, 17, 40, tzinfo=UTC)
    add_run(conn, "incremental", "succeeded", hourly_done - timedelta(minutes=1), finished=hourly_done)
    add_run(conn, "incremental", "failed", hourly_done, finished=hourly_done + timedelta(hours=1))
    add_run(conn, "backfill", "succeeded", hourly_done, finished=hourly_done + timedelta(hours=2))

    kpi = queries.kpis(conn)

    assert (kpi["total"], kpi["last_24h"], kpi["last_7d"]) == (3, 1, 2)
    assert kpi["largest"]["mag"] == 6.1
    assert kpi["largest"]["place"] == "Big one"
    assert kpi["last_ingest"] == hourly_done  # only successful hourly runs count


def test_kpis_on_an_empty_database(conn: psycopg.Connection) -> None:
    kpi = queries.kpis(conn)
    assert (kpi["total"], kpi["largest"], kpi["last_ingest"]) == (0, None, None)


def test_deleted_events_and_other_event_types_never_show(conn: psycopg.Connection, insert_quake) -> None:
    insert_quake("deleted", time=ago(hours=1), mag=7.5, lat=16.0, lon=100.5, status="deleted")
    insert_quake("blast", time=ago(hours=1), mag=3.0, lat=16.0, lon=100.5, type="quarry blast")
    # Stored events stay stored after a downgrade below 2.5, but the page shows M2.5+ only.
    insert_quake("downgraded", time=ago(hours=1), mag=2.3, lat=16.0, lon=100.5)

    assert queries.kpis(conn)["total"] == 0
    assert queries.kpis(conn)["largest"] is None
    assert queries.recent_events(conn, 30, 2.5).empty
    assert queries.near_bangkok(conn).empty
    assert queries.magnitude_bins(conn).empty


def test_recent_events_filter_by_period_and_magnitude(conn: psycopg.Connection, insert_quake) -> None:
    insert_quake("chile", time=ago(hours=2), mag=3.0, lat=-33.5, lon=-71.6)
    insert_quake("two_days", time=ago(days=2), mag=5.0)
    insert_quake("ten_days", time=ago(days=10), mag=6.0)

    assert list(queries.recent_events(conn, 7, 2.5)["event_id"]) == ["chile", "two_days"]  # newest first
    assert list(queries.recent_events(conn, 1, 2.5)["event_id"]) == ["chile"]
    assert list(queries.recent_events(conn, 30, 5.5)["event_id"]) == ["ten_days"]

    chile = queries.recent_events(conn, 1, 2.5).iloc[0]
    assert (chile["lat"], chile["lon"], chile["mag"]) == (-33.5, -71.6, 3.0)
    assert queries.recent_events(conn, 1, 2.5)["mag"].dtype == "float64"  # not Decimal: plotly needs numbers


def test_times_come_back_as_thai_time(conn: psycopg.Connection, insert_quake) -> None:
    quake_at = datetime.now(UTC).replace(hour=20, minute=30, second=0, microsecond=0) - timedelta(days=2)
    insert_quake("evening_utc", time=quake_at, lat=16.0, lon=100.5018)
    add_run(conn, "incremental", "succeeded", datetime(2026, 12, 11, 23, 30, tzinfo=UTC))

    thai = pd.Timestamp(quake_at.replace(tzinfo=None) + timedelta(hours=7))  # 03:30 the next day
    assert queries.recent_events(conn, 7, 2.5).loc[0, "time_utc7"] == thai
    assert queries.near_bangkok(conn).loc[0, "time_utc7"] == thai
    assert queries.ingest_runs(conn).loc[0, "started_utc7"] == pd.Timestamp("2026-12-12 06:30")


def test_near_bangkok_keeps_the_last_year_within_1000_km(conn: psycopg.Connection, insert_quake) -> None:
    month_ago = ago(days=30)
    insert_quake("north_250km", time=month_ago, lat=16.0, lon=100.5018)
    insert_quake("north_950km", time=month_ago, lat=22.3, lon=100.5018)
    insert_quake("north_1060km", time=month_ago, lat=23.3, lon=100.5018)
    insert_quake("tokyo", time=month_ago, lat=35.7, lon=139.7)
    insert_quake("last_year", time=ago(days=400), lat=16.0, lon=100.5018)

    near = queries.near_bangkok(conn).set_index("event_id")

    assert set(near.index) == {"north_250km", "north_950km"}
    assert 245 < near.loc["north_250km", "distance_km"] < 252
    assert 940 < near.loc["north_950km", "distance_km"] < 1000


def test_magnitude_bins_are_half_a_unit_wide(conn: psycopg.Connection, insert_quake) -> None:
    for number, mag in enumerate([2.5, 2.99, 3.0, 4.74, 4.75, None]):
        insert_quake(f"q{number}", mag=mag)

    bins = queries.magnitude_bins(conn)

    assert bins.to_dict("list") == {"mag_bin": [2.5, 3.0, 4.5], "events": [2, 1, 2]}


def test_ingest_runs_lists_the_latest_20_newest_first(conn: psycopg.Connection) -> None:
    first = datetime(2026, 12, 1, tzinfo=UTC)
    for hour in range(20):
        started = first + timedelta(hours=hour)
        add_run(
            conn, "incremental", "succeeded", started, finished=started + timedelta(seconds=42), fetched=hour
        )
    add_run(conn, "backfill", "running", first + timedelta(days=1), error="x" * 500)

    runs = queries.ingest_runs(conn)

    assert len(runs) == 20
    newest = runs.iloc[0]
    assert (newest["mode"], newest["status"], len(newest["error"])) == ("backfill", "running", 200)
    assert pd.isna(newest["duration_s"])
    assert list(runs["fetched"][1:]) == list(range(19, 0, -1))  # the oldest of the 21 runs fell off
    assert runs["duration_s"][1] == 42.0


# --- app.py through AppTest ----------------------------------------------------------------------------

QUAKE_TIME = pd.Timestamp("2026-12-12 14:05")  # Thai time, as the queries return it


def events_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "event_id": ["us1", "us2"],
            "time_utc7": [QUAKE_TIME, QUAKE_TIME - pd.Timedelta(hours=5)],
            "mag": [6.2, 3.1],
            "place": ["Central Myanmar", None],
            "depth_km": [10.0, 35.0],
            "lat": [21.0, -33.0],
            "lon": [96.0, -72.0],
            "url": ["https://earthquake.usgs.gov/earthquakes/eventpage/us1", None],
        }
    )


@pytest.fixture(autouse=True)
def _fresh_streamlit(tmp_path: Path) -> Iterator[None]:
    """Start every test with an empty data cache, and point Streamlit at a secrets file that does not
    exist so no test ever reads a real ~/.streamlit/secrets.toml."""
    st.cache_data.clear()
    with patch_config_options({"secrets.files": [str(tmp_path / "secrets.toml")]}):
        yield


@pytest.fixture
def stub_queries(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, float]]:
    """Replace the database with canned frames; returns the (days, min_mag) of each world-map query."""
    map_queries: list[tuple[int, float]] = []

    def recent_events(conn: None, days: int, min_mag: float) -> pd.DataFrame:
        map_queries.append((days, min_mag))
        return events_frame()

    near = events_frame().iloc[:1].assign(distance_km=[612.4])
    runs = pd.DataFrame(
        {
            "run_id": [2, 1],
            "mode": ["incremental", "backfill"],
            "status": ["failed", "succeeded"],
            "started_utc7": [QUAKE_TIME, QUAKE_TIME - pd.Timedelta(hours=1)],
            "fetched": [0, 1200],
            "inserted": [0, 1100],
            "updated": [0, 3],
            "duration_s": [1.5, 95.0],
            "error": ["USGS returned HTTP 503", None],
        }
    )
    kpis = {
        "total": 1234,
        "last_24h": 40,
        "last_7d": 310,
        "last_ingest": ago(minutes=23, seconds=30),
        "largest": {"mag": 6.2, "place": "Central Myanmar", "time_utc7": QUAKE_TIME},
    }
    fakes: dict[str, Callable[..., Any]] = {
        "connect": lambda url: contextlib.nullcontext(),
        "kpis": lambda conn: kpis,
        "recent_events": recent_events,
        "near_bangkok": lambda conn: near,
        "magnitude_bins": lambda conn: pd.DataFrame({"mag_bin": [2.5, 3.0, 3.5], "events": [900, 300, 34]}),
        "ingest_runs": lambda conn: runs,
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(queries, name, fake)
    return map_queries


def run_app(database_url: str | None = None) -> AppTest:
    app = AppTest.from_file(APP, default_timeout=30)  # the first run imports plotly and pandas
    if database_url:
        app.secrets["DATABASE_URL"] = database_url
    return app.run()


def test_page_renders_every_section(stub_queries: list[tuple[int, float]]) -> None:
    app = run_app("postgresql://stub")

    assert not app.exception
    assert [metric.label for metric in app.metric] == [
        "Earthquakes, last 24 h",
        "Earthquakes, last 7 days",
        "Largest, last 7 days",
        "Last hourly ingest",
    ]
    assert [metric.value for metric in app.metric] == ["40", "310", "M 6.2", "23 min ago"]
    assert [header.value for header in app.subheader] == [
        "Recent earthquakes",
        "Near Thailand",
        "Magnitude distribution",
        "Pipeline health",
    ]
    assert len(app.get("plotly_chart")) == 3  # world map, Bangkok map, magnitude chart
    assert len(app.dataframe) == 4  # two table views, the Near Thailand table, pipeline runs
    assert stub_queries == [(7, 2.5)]  # default filters: last 7 days, M2.5+


def test_times_are_labelled_thai_time(stub_queries: list[tuple[int, float]]) -> None:
    app = run_app("postgresql://stub")

    last_ingest = queries.kpis(None)["last_ingest"]  # the stub: an aware UTC time
    captions = [caption.value for caption in app.caption]
    assert "Central Myanmar, 2026-12-12 14:05 UTC+7" in captions
    assert f"{last_ingest + timedelta(hours=7):%Y-%m-%d %H:%M} UTC+7" in captions
    assert '"Started (UTC+7)"' in app.dataframe[-1].proto.columns
    assert '"Time (UTC+7)"' in app.dataframe[0].proto.columns


def test_sidebar_filters_drive_the_world_map(
    stub_queries: list[tuple[int, float]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://stub")  # the local path: no secrets file at all
    app = run_app()

    app.sidebar.radio[0].set_value(30)
    app.sidebar.slider[0].set_value(4.5)
    app.run()

    assert not app.exception
    assert stub_queries[-1] == (30, 4.5)


def test_no_matching_events_shows_a_message_instead_of_an_empty_map(
    stub_queries: list[tuple[int, float]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queries, "recent_events", lambda conn, days, min_mag: events_frame().iloc[:0])
    monkeypatch.setattr(queries, "near_bangkok", lambda conn: events_frame().iloc[:0])

    app = run_app("postgresql://stub")

    assert not app.exception
    assert [info.value for info in app.info] == [
        "No earthquakes match these filters.",
        "No earthquakes near Thailand in this period.",
    ]
    assert len(app.get("plotly_chart")) == 1  # only the magnitude chart is left
    assert [header.value for header in app.subheader][-1] == "Pipeline health"


def test_missing_tables_show_the_setup_steps(
    stub_queries: list[tuple[int, float]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def not_migrated(conn: None) -> dict[str, Any]:
        raise psycopg.errors.UndefinedTable('relation "earthquakes" does not exist')

    monkeypatch.setattr(queries, "kpis", not_migrated)

    app = run_app("postgresql://stub")

    assert not app.exception
    assert "uv run quake migrate" in app.info[0].value
    assert not app.metric
    assert not app.subheader


def test_empty_database_shows_the_setup_steps(database_url: str) -> None:
    app = run_app(database_url)  # the real query layer against the migrated, empty test database

    assert not app.exception
    assert "uv run quake migrate" in app.info[0].value
    assert not app.metric


def test_missing_database_url_is_an_error() -> None:
    app = run_app()

    assert not app.exception
    assert "DATABASE_URL is not set" in app.error[0].value
    assert not app.metric
