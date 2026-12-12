import copy
import logging
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import psycopg
import pytest
import responses
from responses import matchers

from quake.backfill import month_windows, run_backfill
from quake.ingest import run_incremental
from quake.usgs import UsgsClient, UsgsError

QUERY = "https://earthquake.usgs.gov/fdsnws/event/1/query"
OCT = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC))
NOV = (datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC))
EMPTY_PAGE = {"type": "FeatureCollection", "metadata": {"status": 200}, "features": []}


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


@pytest.fixture
def mocked() -> Iterator[responses.RequestsMock]:
    with responses.RequestsMock() as rsps:
        yield rsps


@pytest.fixture
def client(settings) -> UsgsClient:
    return UsgsClient(settings.usgs_base_url, settings.user_agent, sleep=lambda _: None)


def expect_window(
    mocked: responses.RequestsMock, window: tuple[datetime, datetime], body: dict[str, Any], status: int = 200
) -> None:
    """Answer exactly the backfill query for one window: minmagnitude, no deleted events."""
    params = {
        "format": "geojson",
        "jsonerror": "true",
        "starttime": f"{window[0]:%Y-%m-%dT%H:%M:%S}",
        "endtime": f"{window[1]:%Y-%m-%dT%H:%M:%S}",
        "minmagnitude": 2.5,
        "orderby": "time-asc",
        "limit": 1000,
        "offset": 1,
    }
    mocked.get(QUERY, status=status, json=body, match=[matchers.query_param_matcher(params)])


def backfill_runs(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute(
        "select window_start, window_end, status, fetched, inserted from ingest_runs"
        " where mode = 'backfill' order by run_id"
    ).fetchall()


# --- month_windows ---


def test_month_windows_start_equal_to_end_is_empty() -> None:
    assert month_windows(date(2024, 5, 1), date(2024, 5, 1)) == []
    assert month_windows(date(2024, 5, 2), date(2024, 5, 1)) == []


def test_month_windows_partial_months() -> None:
    assert month_windows(date(2024, 1, 15), date(2024, 3, 10)) == [
        (utc(2024, 1, 15), utc(2024, 2, 1)),
        (utc(2024, 2, 1), utc(2024, 3, 1)),
        (utc(2024, 3, 1), utc(2024, 3, 10)),
    ]
    assert month_windows(date(2024, 5, 31), date(2024, 6, 1)) == [(utc(2024, 5, 31), utc(2024, 6, 1))]


def test_month_windows_cross_a_year_boundary() -> None:
    assert month_windows(date(2023, 12, 1), date(2024, 2, 1)) == [
        (utc(2023, 12, 1), utc(2024, 1, 1)),
        (utc(2024, 1, 1), utc(2024, 2, 1)),
    ]


def test_month_windows_leap_february() -> None:
    [(start, end)] = month_windows(date(2024, 2, 1), date(2024, 3, 1))
    assert (end - start).days == 29
    [(start, end)] = month_windows(date(2023, 2, 1), date(2023, 3, 1))
    assert (end - start).days == 28


def test_month_windows_five_years_is_sixty_windows() -> None:
    windows = month_windows(date(2021, 12, 1), date(2026, 12, 1))
    assert len(windows) == 60
    assert all(start.tzinfo is UTC and end.tzinfo is UTC for start, end in windows)


# --- run_backfill ---


def test_backfill_loads_each_month_and_records_a_run_per_window(
    conn: psycopg.Connection, mocked, client: UsgsClient, settings, usgs_json, caplog
) -> None:
    expect_window(mocked, OCT, EMPTY_PAGE)
    expect_window(mocked, NOV, usgs_json("query_page.json"))

    with caplog.at_level(logging.INFO, logger="quake.backfill"):
        report = run_backfill(conn, client, settings, date(2026, 10, 1), date(2026, 12, 1))

    assert (report.windows_done, report.windows_skipped, report.fetched, report.result.inserted) == (
        2,
        0,
        3,
        3,
    )
    assert backfill_runs(conn) == [(*OCT, "succeeded", 0, 0), (*NOV, "succeeded", 3, 3)]
    assert "backfill 1/2 [2026-10-01, 2026-11-01)" in caplog.text
    assert "backfill 2/2 [2026-11-01, 2026-12-01): fetched 3, inserted 3" in caplog.text


def test_backfill_skips_succeeded_windows_unless_forced(
    conn: psycopg.Connection, mocked, client: UsgsClient, settings, usgs_json
) -> None:
    for window, status in ((OCT, "succeeded"), (NOV, "failed")):
        conn.execute(
            "insert into ingest_runs (mode, status, window_start, window_end)"
            " values ('backfill', %s, %s, %s)",
            (status, *window),
        )
    expect_window(mocked, NOV, usgs_json("query_page.json"))

    report = run_backfill(conn, client, settings, date(2026, 10, 1), date(2026, 12, 1))
    assert (report.windows_done, report.windows_skipped) == (1, 1)  # a failed run does not count as done

    expect_window(mocked, OCT, EMPTY_PAGE)
    expect_window(mocked, NOV, usgs_json("query_page.json"))
    report = run_backfill(conn, client, settings, date(2026, 10, 1), date(2026, 12, 1), force=True)
    assert (report.windows_done, report.windows_skipped, report.result.unchanged) == (2, 0, 3)


def test_backfill_records_a_failed_window_reraises_and_resumes(
    conn: psycopg.Connection, mocked, client: UsgsClient, settings, usgs_json
) -> None:
    expect_window(mocked, OCT, EMPTY_PAGE)
    expect_window(mocked, NOV, usgs_json("error_limit.json"), status=400)

    with pytest.raises(UsgsError, match="exceeds search limit"):
        run_backfill(conn, client, settings, date(2026, 10, 1), date(2026, 12, 1))

    assert backfill_runs(conn) == [(*OCT, "succeeded", 0, 0), (*NOV, "failed", 0, 0)]
    error = conn.execute("select error from ingest_runs where status = 'failed'").fetchone()[0]
    assert error.startswith("UsgsError: USGS /query HTTP 400")

    expect_window(mocked, NOV, usgs_json("query_page.json"))
    report = run_backfill(conn, client, settings, date(2026, 10, 1), date(2026, 12, 1))
    assert (report.windows_done, report.windows_skipped, report.result.inserted) == (1, 1, 3)


def serve_one_per_page(mocked: responses.RequestsMock, features: list[dict], params: dict[str, Any]) -> None:
    """Answer a page_size=1 client: one feature per offset, then an empty page."""
    for offset, feature in enumerate([*features, None], 1):
        mocked.get(
            QUERY,
            json={**EMPTY_PAGE, "features": [feature] if feature else []},
            match=[matchers.query_param_matcher({**params, "offset": offset}, strict_match=False)],
        )


def test_events_that_list_each_other_stay_apart_and_never_flip(
    conn: psycopg.Connection, mocked, settings, usgs_json
) -> None:
    """Regression: the 2023-02 backfill came up one event short. pr2023057002 lists us6000jrmm, but USGS
    keeps us6000jrmm as its own live event. One feature per page forces the cross-batch USGS lookup."""
    features = usgs_json("stale_association.json")["features"]  # 7 real features in time order
    client = UsgsClient(settings.usgs_base_url, settings.user_agent, page_size=1, sleep=lambda _: None)
    lookup = mocked.get(
        QUERY,
        json=usgs_json("eventid_us6000jrmm.json"),  # real answer: HTTP 200, the feature us6000jrmm
        match=[matchers.query_param_matcher({"eventid": "us6000jrmm"}, strict_match=False)],
    )
    serve_one_per_page(mocked, features, {"minmagnitude": "2.5"})

    report = run_backfill(conn, client, settings, date(2023, 2, 26), date(2023, 2, 27))

    assert report.result.inserted == 7
    assert dict(conn.execute("select alias_id, event_id from event_aliases").fetchall()) == {
        f["id"]: f["id"] for f in features
    }
    assert lookup.call_count == 1

    # Later versions of both events must each land on their own row, never on the other one.
    newer = []
    for event_id, mag in (("us6000jrmm", 3.3), ("pr2023057002", 3.6)):
        feature = copy.deepcopy(next(f for f in features if f["id"] == event_id))
        feature["properties"].update(mag=mag, updated=feature["properties"]["updated"] + 86_400_000)
        newer.append(feature)
    serve_one_per_page(mocked, newer, {"includedeleted": "true"})

    run_incremental(conn, client, settings)

    assert conn.execute(
        "select event_id, preferred_id, mag from earthquakes"
        " where event_id in ('us6000jrmm', 'pr2023057002') order by event_id"
    ).fetchall() == [
        ("pr2023057002", "pr2023057002", Decimal("3.6")),
        ("us6000jrmm", "us6000jrmm", Decimal("3.3")),
    ]
    assert lookup.call_count == 2  # one more lookup: the cache lives for a single run
