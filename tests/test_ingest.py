import copy
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest
import responses
from responses import matchers

from quake.backfill import run_backfill
from quake.ingest import get_watermark, run_incremental
from quake.parse import ms_to_utc
from quake.usgs import UsgsClient, UsgsError

QUERY = "https://earthquake.usgs.gov/fdsnws/event/1/query"
T0 = datetime(2026, 12, 2, tzinfo=UTC)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@pytest.fixture
def mocked() -> Iterator[responses.RequestsMock]:
    with responses.RequestsMock() as rsps:
        yield rsps


@pytest.fixture
def client(settings) -> UsgsClient:
    return UsgsClient(settings.usgs_base_url, settings.user_agent, sleep=lambda _: None)


@pytest.fixture
def make_feature(usgs_json):
    """A real USGS feature with a new id, magnitude, `updated` time and optional associated ids."""
    template = usgs_json("query_page.json")["features"][1]

    def _make(
        event_id: str, *, updated: datetime, mag: float | None = 4.5, also: tuple[str, ...] = ()
    ) -> dict[str, Any]:
        feature = copy.deepcopy(template)
        feature["id"] = event_id
        feature["properties"].update(
            mag=mag,
            ids=",".join(["", event_id, *also, ""]),
            updated=int((updated - EPOCH) / timedelta(milliseconds=1)),
        )
        return feature

    return _make


def page(*features: dict[str, Any]) -> dict[str, Any]:
    return {"type": "FeatureCollection", "metadata": {"status": 200}, "features": list(features)}


def incremental_params(updated_after: str, **extra: Any) -> dict[str, Any]:
    return {
        "format": "geojson",
        "jsonerror": "true",
        "updatedafter": updated_after,
        "starttime": "1900-01-01",
        "includedeleted": "true",
        "orderby": "time-asc",
        "limit": 1000,
        "offset": 1,
        **extra,
    }


def add_run(
    conn: psycopg.Connection,
    mode: str,
    status: str,
    *,
    max_updated_seen: datetime | None = None,
    started_at: datetime | None = None,
    window: tuple[datetime | None, datetime | None] = (None, None),
) -> None:
    conn.execute(
        """
        insert into ingest_runs (mode, status, max_updated_seen, started_at, window_start, window_end)
        values (%s, %s, %s, coalesce(%s, now()), %s, %s)
        """,
        (mode, status, max_updated_seen, started_at, *window),
    )


def run_row(conn: psycopg.Connection, run_id: int) -> tuple:
    return conn.execute(
        "select status, fetched, inserted, updated, max_updated_seen, finished_at is not null, error"
        " from ingest_runs where run_id = %s",
        (run_id,),
    ).fetchone()


def count(conn: psycopg.Connection, table: str) -> int:
    return conn.execute(f"select count(*) from {table}").fetchone()[0]


# --- watermark rules ---


def test_watermark_is_latest_succeeded_incremental_run(conn: psycopg.Connection) -> None:
    add_run(conn, "incremental", "succeeded", max_updated_seen=T0)
    add_run(conn, "incremental", "succeeded", max_updated_seen=T0 + timedelta(hours=1))
    add_run(conn, "incremental", "failed", max_updated_seen=T0 + timedelta(hours=5))
    add_run(conn, "incremental", "running", max_updated_seen=T0 + timedelta(hours=6))
    add_run(
        conn, "backfill", "succeeded", started_at=T0 + timedelta(days=9), window=(T0, T0 + timedelta(days=9))
    )

    assert get_watermark(conn, now=T0 + timedelta(days=30)) == T0 + timedelta(hours=1)


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        # Backfilled range ended before the backfill started: resume from the range end.
        ([(T0 + timedelta(days=2), T0 - timedelta(days=30), T0)], T0),
        # Range reaches past the start time: resume from when the backfill started.
        ([(T0 + timedelta(days=2), T0, T0 + timedelta(days=30))], T0 + timedelta(days=2)),
        # Several runs: least(min(started_at), max(window_end)).
        (
            [
                (T0 + timedelta(days=3), T0 - timedelta(days=60), T0 - timedelta(days=30)),
                (T0 + timedelta(days=2), T0 - timedelta(days=30), T0 + timedelta(days=1)),
            ],
            T0 + timedelta(days=1),
        ),
    ],
)
def test_first_incremental_run_after_a_backfill(
    conn: psycopg.Connection, runs: list[tuple[datetime, datetime, datetime]], expected: datetime
) -> None:
    for started_at, window_start, window_end in runs:
        add_run(conn, "backfill", "succeeded", started_at=started_at, window=(window_start, window_end))
    add_run(
        conn, "backfill", "failed", started_at=T0 - timedelta(days=99), window=(T0, T0 + timedelta(days=99))
    )
    add_run(conn, "incremental", "failed", max_updated_seen=T0 + timedelta(days=50))

    assert get_watermark(conn, now=T0 + timedelta(days=100)) == expected


def test_first_run_on_a_fresh_database_looks_back_one_day(conn: psycopg.Connection) -> None:
    add_run(conn, "incremental", "failed", max_updated_seen=T0 + timedelta(hours=5))
    add_run(conn, "backfill", "running", window=(T0, T0 + timedelta(days=30)))

    assert get_watermark(conn, now=T0) == T0 - timedelta(days=1)


# --- run_incremental ---


def test_incremental_run_queries_usgs_and_records_success(
    conn: psycopg.Connection, mocked, client: UsgsClient, settings, usgs_json
) -> None:
    add_run(conn, "incremental", "succeeded", max_updated_seen=T0)
    # Strict match: no minmagnitude, all-time starttime, deleted events included.
    mocked.get(
        QUERY,
        json=usgs_json("query_page.json"),
        match=[matchers.query_param_matcher(incremental_params("2026-12-01T23:45:00"))],
    )

    report = run_incremental(conn, client, settings)

    newest = ms_to_utc(1796252100040)
    assert report.updated_after == T0 - timedelta(minutes=15)
    assert (report.fetched, report.result.inserted, report.max_updated_seen) == (3, 3, newest)
    assert run_row(conn, report.run_id) == ("succeeded", 3, 3, 0, newest, True, None)
    assert get_watermark(conn, now=T0) == newest
    assert count(conn, "raw_events") == 3


def test_watermark_advances_over_skipped_and_unparseable_features(
    conn: psycopg.Connection, mocked, client: UsgsClient, settings, make_feature
) -> None:
    now = datetime(2026, 12, 12, 6, 17, tzinfo=UTC)
    u1, u2, u3 = (now - timedelta(hours=h) for h in (3, 2, 1))
    small = make_feature("us1small", updated=u2, mag=1.0)
    mocked.get(
        QUERY,
        json=page(make_feature("us1good", updated=u1), small),
        match=[
            matchers.query_param_matcher(incremental_params("2026-12-11T06:02:00"))
        ],  # now - 1 day - 15 min
    )
    broken = make_feature("us1broken", updated=u3)
    broken["geometry"] = None
    mocked.get(
        QUERY,
        json=page(broken),
        match=[matchers.query_param_matcher({"updatedafter": "2026-12-12T04:02:00"}, strict_match=False)],
    )

    first = run_incremental(conn, client, settings, now=now)
    second = run_incremental(conn, client, settings, now=now)

    assert (first.result.inserted, first.result.skipped, first.max_updated_seen) == (1, 1, u2)
    assert (second.fetched, second.result.inserted, second.max_updated_seen) == (1, 0, u3)
    assert get_watermark(conn, now=now) == u3


def test_empty_response_keeps_the_previous_watermark(
    conn: psycopg.Connection, mocked, client: UsgsClient, settings
) -> None:
    add_run(conn, "incremental", "succeeded", max_updated_seen=T0)
    mocked.get(QUERY, json=page())

    report = run_incremental(conn, client, settings)

    assert (report.fetched, report.max_updated_seen) == (0, T0)
    assert run_row(conn, report.run_id) == ("succeeded", 0, 0, 0, T0, True, None)


def test_failed_run_is_recorded_and_does_not_advance_the_watermark(
    conn: psycopg.Connection, mocked, client: UsgsClient, settings, usgs_json
) -> None:
    add_run(conn, "incremental", "succeeded", max_updated_seen=T0)
    mocked.get(QUERY, status=400, json=usgs_json("error_limit.json"))

    with pytest.raises(UsgsError):
        run_incremental(conn, client, settings)

    status, fetched, _, _, max_updated_seen, finished, error = conn.execute(
        "select status, fetched, inserted, updated, max_updated_seen, finished_at is not null, error"
        " from ingest_runs order by run_id desc limit 1"
    ).fetchone()
    assert (status, fetched, max_updated_seen, finished) == ("failed", 0, None, True)
    assert error.startswith("UsgsError: USGS /query HTTP 400")
    assert "exceeds search limit" in error
    assert get_watermark(conn, now=T0) == T0


def test_pages_are_written_one_transaction_each(
    conn: psycopg.Connection, mocked, settings, make_feature
) -> None:
    add_run(conn, "incremental", "succeeded", max_updated_seen=T0)
    client = UsgsClient(
        settings.usgs_base_url, settings.user_agent, page_size=2, max_attempts=1, sleep=lambda _: None
    )
    first_page = [make_feature(f"us1page{n}", updated=T0 + timedelta(minutes=n)) for n in (1, 2)]
    mocked.get(
        QUERY, json=page(*first_page), match=[matchers.query_param_matcher({"offset": 1}, strict_match=False)]
    )
    mocked.get(QUERY, status=500, match=[matchers.query_param_matcher({"offset": 3}, strict_match=False)])

    with pytest.raises(UsgsError):
        run_incremental(conn, client, settings)

    assert count(conn, "earthquakes") == 2  # page 1 stayed written when page 2 failed
    assert conn.execute("select status from ingest_runs order by run_id desc limit 1").fetchone() == (
        "failed",
    )
    assert get_watermark(conn, now=T0) == T0


def test_raw_events_written_only_by_incremental_runs(
    conn: psycopg.Connection, mocked, client: UsgsClient, settings, usgs_json
) -> None:
    mocked.get(
        QUERY,
        json=usgs_json("query_page.json"),
        match=[matchers.query_param_matcher({"endtime": "2026-12-01T00:00:00"}, strict_match=False)],
    )
    mocked.get(
        QUERY,
        json=usgs_json("query_page.json"),
        match=[matchers.query_param_matcher({"includedeleted": "true"}, strict_match=False)],
    )

    run_backfill(conn, client, settings, date(2026, 11, 1), date(2026, 12, 1))
    assert (count(conn, "earthquakes"), count(conn, "raw_events")) == (3, 0)

    run_incremental(conn, client, settings, now=T0)
    assert (count(conn, "earthquakes"), count(conn, "raw_events")) == (3, 3)


def test_usgs_lookups_are_cached_for_the_whole_run(
    conn: psycopg.Connection, mocked, settings, make_feature, insert_quake, usgs_json
) -> None:
    insert_quake("us6000jrmm", updated=T0 - timedelta(days=9))
    add_run(conn, "incremental", "succeeded", max_updated_seen=T0)
    client = UsgsClient(settings.usgs_base_url, settings.user_agent, page_size=2, sleep=lambda _: None)
    listing = [
        make_feature(f"pr1stale{n}", updated=T0 + timedelta(minutes=n), also=("us6000jrmm",))
        for n in (1, 2, 3)
    ]
    mocked.get(
        QUERY,
        json=page(*listing[:2]),
        match=[matchers.query_param_matcher({"offset": 1}, strict_match=False)],
    )
    mocked.get(
        QUERY, json=page(listing[2]), match=[matchers.query_param_matcher({"offset": 3}, strict_match=False)]
    )
    lookup = mocked.get(
        QUERY,
        json=usgs_json("eventid_us6000jrmm.json"),  # real answer: us6000jrmm is its own live event
        match=[matchers.query_param_matcher({"eventid": "us6000jrmm"}, strict_match=False)],
    )

    report = run_incremental(conn, client, settings)

    assert lookup.call_count == 1  # three listings on two pages, one question to USGS
    assert report.result.inserted == 3
    assert count(conn, "earthquakes") == 4
