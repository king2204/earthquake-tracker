import math
import statistics
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from quake import db
from quake.insights import InsightResult, run_insights, to_markdown

NAMES = [
    "01_by_region",
    "02_magnitude_revisions",
    "03_near_bangkok",
    "04_magnitude_bins",
    "05_myanmar_aftershocks",
]


def insight(conn: psycopg.Connection, name: str) -> InsightResult:
    return next(result for result in run_insights(conn) if result.name == name)


def add_revision(
    conn: psycopg.Connection, event_id: str, day: int, mag: float | None, status: str = "reviewed"
) -> None:
    conn.execute(
        "insert into earthquake_revisions (event_id, updated, mag, status) values (%s, %s, %s, %s)",
        (event_id, datetime(2026, 12, day, tzinfo=UTC), mag, status),
    )


def span(low: object, high: object) -> str:
    return f"{low}\u2013{high}"  # the SQL labels ranges with an en dash


def test_every_insight_has_a_title_and_runs_on_an_empty_database(conn: psycopg.Connection) -> None:
    results = run_insights(conn)

    assert [r.name for r in results] == NAMES
    assert all(r.title and not r.title.startswith("--") for r in results)
    rows = {r.name: r.rows for r in results}
    assert rows.pop("02_magnitude_revisions") == [("all", 0, 0, Decimal("0.0"), Decimal("0.00"))]
    assert all(found == [] for found in rows.values())


def test_runs_on_its_own_autocommit_connection(database_url: str) -> None:
    with db.connect(database_url) as fresh:
        results = run_insights(fresh)

        assert [r.name for r in results] == NAMES
        assert fresh.execute("show transaction_read_only").fetchone() == ("off",)  # only that transaction


def test_by_region(conn: psycopg.Connection, insert_quake: Callable[..., str]) -> None:
    places = [
        "5 km N of Akutan, Alaska",
        "Andreanof Islands, Aleutian Islands, Alaska",  # text after the last comma
        "Alaska",  # no comma: the whole place
        "30 km E of Iwaki, Japan",
        "20 km S of Ofunato, Japan",
        "Fiji region",
        None,
    ]
    for i, place in enumerate(places):
        insert_quake(f"q{i}", place=place)
    insert_quake("deleted", place="Alaska", status="deleted")
    insert_quake("explosion", place="Alaska", type="explosion")
    insert_quake("downgraded", place="Alaska", mag=2.4)
    insert_quake("no_mag", place="Alaska", mag=None)

    result = insight(conn, "01_by_region")

    assert result.columns == ["region", "events", "share_pct"]
    assert result.rows == [
        ("Alaska", 3, Decimal("42.9")),
        ("Japan", 2, Decimal("28.6")),
        ("Fiji region", 1, Decimal("14.3")),
        ("Unknown", 1, Decimal("14.3")),
    ]


def test_by_region_keeps_the_top_15_with_shares_of_all_events(
    conn: psycopg.Connection, insert_quake: Callable[..., str]
) -> None:
    for i in range(16):
        insert_quake(f"q{i}", place=f"Region {i:02d}")
    insert_quake("extra", place="Region 07")

    rows = insight(conn, "01_by_region").rows

    assert len(rows) == 15
    assert rows[0] == ("Region 07", 2, Decimal("11.8"))  # 2 of 17
    assert rows[1] == ("Region 00", 1, Decimal("5.9"))
    assert "Region 15" not in {row[0] for row in rows}


def test_magnitude_revisions_with_one_revision_per_event_gives_zeros(
    conn: psycopg.Connection, insert_quake: Callable[..., str]
) -> None:
    for event_id in ("a", "b"):
        insert_quake(event_id, mag=5.0)
        add_revision(conn, event_id, 1, 5.0)

    assert insight(conn, "02_magnitude_revisions").rows == [("all", 0, 0, Decimal("0.0"), Decimal("0.00"))]


def test_magnitude_revisions(conn: psycopg.Connection, insert_quake: Callable[..., str]) -> None:
    history: dict[str, tuple[str, str, list[float]]] = {  # event: (current status, type, magnitudes in order)
        "changed": ("reviewed", "earthquake", [5.0, 5.3]),
        "same": ("reviewed", "earthquake", [4.0, 4.0, 4.0]),
        "auto": ("automatic", "earthquake", [3.0, 2.6]),
        "downgraded": ("reviewed", "earthquake", [2.6, 2.3]),  # now below 2.5: out of scope
        "single": ("reviewed", "earthquake", [5.0]),
        "deleted": ("deleted", "earthquake", [5.0, 4.0]),
        "blast": ("reviewed", "quarry blast", [3.0, 2.7]),
    }
    for event_id, (status, kind, mags) in history.items():
        insert_quake(event_id, mag=mags[-1], status=status, type=kind)
        for day, mag in enumerate(mags, start=1):
            add_revision(conn, event_id, day, mag)

    result = insight(conn, "02_magnitude_revisions")

    assert result.columns == ["status", "events", "mag_changed", "changed_pct", "avg_abs_change"]
    assert result.rows == [
        ("automatic", 1, 1, Decimal("100.0"), Decimal("0.40")),
        ("reviewed", 2, 1, Decimal("50.0"), Decimal("0.30")),
        ("all", 3, 2, Decimal("66.7"), Decimal("0.35")),
    ]


def test_near_bangkok_per_year(conn: psycopg.Connection, insert_quake: Callable[..., str]) -> None:
    inside, edge, outside = (16.0, 100.5), (22.70, 100.5018), (22.90, 100.5018)  # 248, 990, 1,012 km
    rows = [
        ("new_year", datetime(2024, 12, 31, 23, 30, tzinfo=UTC), 4.0, inside, "near Phrae, Thailand"),
        ("big_2024", datetime(2024, 6, 1, tzinfo=UTC), 5.5, edge, "Laos-China border region"),
        ("far_2024", datetime(2024, 7, 1, tzinfo=UTC), 6.0, outside, "Yunnan, China"),
        ("only_2025", datetime(2025, 2, 1, tzinfo=UTC), 3.0, inside, None),
    ]
    for event_id, time, mag, (lat, lon), place in rows:
        insert_quake(event_id, time=time, mag=mag, lat=lat, lon=lon, place=place)
    insert_quake(
        "deleted", time=datetime(2025, 3, 1, tzinfo=UTC), mag=7.0, lat=16.0, lon=100.5, status="deleted"
    )
    insert_quake("small", time=datetime(2025, 3, 1, tzinfo=UTC), mag=2.4, lat=16.0, lon=100.5)
    conn.execute("set timezone = 'Asia/Bangkok'")  # years must still be UTC years

    result = insight(conn, "03_near_bangkok")

    assert result.columns == ["year", "events", "max_mag", "largest_place"]
    assert result.rows == [
        (2024, 2, Decimal("5.5"), "Laos-China border region"),
        (2025, 1, Decimal("3.0"), "Unknown"),
    ]


def test_magnitude_bins_and_b_value(conn: psycopg.Connection, insert_quake: Callable[..., str]) -> None:
    mags = [2.5, 2.5, 2.53] + [2.6] * 5 + [2.64, 2.66] + [2.7] * 3 + [3.1, 3.1, 4.0, 5.2, 5.9]
    for i, mag in enumerate(mags):
        insert_quake(f"q{i}", mag=mag)
    insert_quake("deleted", mag=2.6, status="deleted")
    insert_quake("explosion", mag=2.6, type="explosion")
    insert_quake("small", mag=2.4)
    # Rounded to 0.1, the 2.6 bin is the most populated (2.6 x5 and 2.64), so Mc = 2.6.
    at_least_mc = [2.6] * 6 + [2.7] * 4 + [3.1, 3.1, 4.0, 5.2, 5.9]
    b = math.log10(math.e) / (statistics.mean(at_least_mc) - (2.6 - 0.05))

    result = insight(conn, "04_magnitude_bins")

    assert result.columns == ["magnitude", "events", "n_at_least_m"]
    assert result.rows == [
        (span("2.5", "3.0"), 13, 18),
        (span("3.0", "3.5"), 2, 5),
        (span("4.0", "4.5"), 1, 3),
        (span("5.0", "5.5"), 1, 2),
        (span("5.5", "6.0"), 1, 1),
        (f"b = {b:.2f} (Mc = 2.6, 15 events with M ≥ Mc)", None, None),
    ]
    assert f"{b:.2f}" == "0.69"


def test_myanmar_aftershocks_per_week(conn: psycopg.Connection, insert_quake: Callable[..., str]) -> None:
    mainshock = datetime(2025, 3, 28, 6, 20, 52, tzinfo=UTC)
    near, edge_in, edge_out = (21.7, 95.9), (24.6, 95.9), (24.8, 95.9)  # 35, 287, 309 km from the epicentre
    quakes = [
        ("mainshock", timedelta(0), 7.7, (22.011, 95.936), {}),
        ("week1_a", timedelta(minutes=12), 6.7, near, {}),  # same hour but below M7.5: not the mainshock
        ("week1_b", timedelta(days=1), 4.5, (22.5, 96.1), {}),
        ("week1_c", timedelta(days=3), 3.0, edge_in, {}),
        ("week2", timedelta(days=10), 4.0, (19.4, 95.9), {}),  # 289 km
        ("week13", timedelta(days=89), 3.5, near, {}),
        ("too_far", timedelta(days=2), 4.0, edge_out, {}),
        ("too_far_south", timedelta(days=2), 4.0, (19.3, 95.9), {}),  # 300.2 km
        ("too_late", timedelta(days=91), 4.0, near, {}),
        ("foreshock", -timedelta(days=1), 4.0, near, {}),
        ("deleted", timedelta(days=1), 4.0, near, {"status": "deleted"}),
        ("blast", timedelta(days=1), 4.0, near, {"type": "quarry blast"}),
        ("small", timedelta(days=1), 2.4, near, {}),
    ]
    for event_id, offset, mag, (lat, lon), extra in quakes:
        insert_quake(event_id, time=mainshock + offset, mag=mag, lat=lat, lon=lon, **extra)
    insert_quake("kamchatka", time=datetime(2025, 7, 29, 23, 24, tzinfo=UTC), mag=8.8, lat=52.5, lon=160.3)

    result = insight(conn, "05_myanmar_aftershocks")

    counts = {1: 3, 2: 1, 13: 1}
    assert result.columns == ["week", "days_after", "aftershocks"]
    assert result.rows == [
        (week, span((week - 1) * 7, min(week * 7, 90)), counts.get(week, 0)) for week in range(1, 14)
    ]


def test_to_markdown() -> None:
    results = [
        InsightResult(
            "01_example",
            "Example",
            ["name", "value", "share"],
            [("a|b", 1.23456, Decimal("12.5")), (None, 2.0, Decimal("0.0"))],
        ),
        InsightResult("02_empty", "Nothing yet", ["n"], []),
    ]

    assert to_markdown(results) == (
        "### Example\n"
        "\n"
        "| name | value | share |\n"
        "| --- | --- | --- |\n"
        "| a\\|b | 1.23 | 12.5 |\n"
        "|  | 2.00 | 0.0 |\n"
        "\n"
        "### Nothing yet\n"
        "\n"
        "_no rows_"
    )


@pytest.mark.parametrize("first_line", ["select 1", "-- title:   ", "-- a comment"])
def test_missing_title_is_a_clear_error(conn: psycopg.Connection, tmp_path: Path, first_line: str) -> None:
    (tmp_path / "01_untitled.sql").write_text(f"{first_line}\nselect 1;\n")

    with pytest.raises(ValueError, match=r"01_untitled\.sql: the first line must be '-- title: <title>'"):
        run_insights(conn, tmp_path)


def test_queries_run_read_only(conn: psycopg.Connection, tmp_path: Path) -> None:
    (tmp_path / "01_write.sql").write_text(
        "-- title: Write attempt\nselect nextval('ingest_runs_run_id_seq');\n"
    )

    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        run_insights(conn, tmp_path)
