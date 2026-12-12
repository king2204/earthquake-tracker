"""Hourly incremental ingestion driven by USGS `updated` times."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from itertools import batched
from typing import Any

import psycopg

from quake import store
from quake.config import Settings
from quake.parse import ms_to_utc, parse_features
from quake.store import UpsertResult
from quake.usgs import UsgsClient

log = logging.getLogger(__name__)

OVERLAP = timedelta(minutes=15)  # re-read a little before the watermark; writes are idempotent
FIRST_RUN_LOOKBACK = timedelta(days=1)
# Without an explicit starttime USGS searches only the last 30 days of origin times, silently dropping
# updates to older events.
ALL_TIME = "1900-01-01"


@dataclass(frozen=True)
class IngestReport:
    run_id: int
    updated_after: datetime  # the `updatedafter` value sent to USGS
    fetched: int  # features received (all magnitudes)
    result: UpsertResult
    max_updated_seen: datetime  # becomes the next watermark


def get_watermark(conn: psycopg.Connection, now: datetime) -> datetime:
    """Where the next incremental run starts reading (OVERLAP is subtracted later).

    1. max(max_updated_seen) over succeeded incremental runs, if there are any;
    2. else least(min(started_at), max(window_end)) over succeeded backfill runs: catches events
       updated after the backfill fetched them and events newer than the backfilled range;
    3. else now - FIRST_RUN_LOOKBACK.
    Uses aggregates, never started_at ordering (SQL now() is frozen inside one transaction).
    """
    (watermark,) = conn.execute(
        """
        select coalesce(
            (select max(max_updated_seen) from ingest_runs
             where mode = 'incremental' and status = 'succeeded'),
            (select least(min(started_at), max(window_end)) from ingest_runs
             where mode = 'backfill' and status = 'succeeded'))
        """
    ).fetchone()
    return watermark if watermark is not None else now - FIRST_RUN_LOOKBACK


def run_incremental(
    conn: psycopg.Connection,
    client: UsgsClient,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> IngestReport:
    """One incremental run.

    Insert an ingest_runs row (mode='incremental', status='running'), query USGS with
    updatedafter=watermark - OVERLAP, starttime=1900-01-01, includedeleted=true (all magnitudes),
    upsert each page with keep_raw=True and min_mag=settings.min_magnitude, then mark the run
    succeeded with counts and max_updated_seen = the larger of the previous watermark and the max
    `updated` over ALL fetched features. On any error mark the run failed with the error text and
    re-raise.
    """
    watermark = get_watermark(conn, now or datetime.now(UTC))
    updated_after = watermark - OVERLAP
    run_id = start_run(conn, "incremental")
    log.info("incremental run %d: events updated after %s", run_id, updated_after.isoformat())
    try:
        fetched, result, seen = load_pages(
            conn,
            client,
            min_mag=settings.min_magnitude,
            keep_raw=True,
            updatedafter=updated_after,
            starttime=ALL_TIME,
            includedeleted=True,
        )
    except Exception as exc:
        fail_run(conn, run_id, exc)
        raise
    # Never below the old watermark: the overlap can return only features we had already seen.
    max_updated_seen = max(watermark, seen) if seen is not None else watermark
    succeed_run(conn, run_id, fetched, result, max_updated_seen)
    log.info(
        "incremental run %d: fetched %d, %s, watermark %s",
        run_id,
        fetched,
        result,
        max_updated_seen.isoformat(),
    )
    return IngestReport(run_id, updated_after, fetched, result, max_updated_seen)


def load_pages(
    conn: psycopg.Connection, client: UsgsClient, *, min_mag: float, keep_raw: bool, **params: Any
) -> tuple[int, UpsertResult, datetime | None]:
    """Fetch every feature matching params and upsert them one page (one transaction) at a time.
    USGS id lookups (client.resolve) are cached for the whole call, i.e. one run.

    Returns (features fetched, combined result, max `updated` over every fetched feature, including
    ones skipped by the magnitude filter or that failed to parse; None if nothing came back).
    """
    resolve = cache(client.resolve)
    fetched, result, seen = 0, UpsertResult(), None
    for page in batched(client.iter_features(**params), client.page_size):
        quakes, _ = parse_features(page, keep_raw=keep_raw)  # bad features are logged there
        result += store.upsert_batch(conn, quakes, min_mag=min_mag, keep_raw=keep_raw, resolve=resolve)
        fetched += len(page)
        seen = max(filter(None, [seen, *map(_feature_updated, page)]), default=None)
    return fetched, result, seen


def start_run(
    conn: psycopg.Connection,
    mode: str,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> int:
    """Record a running ingest_runs row in its own transaction, so a later failure can still mark it."""
    with conn.transaction():
        (run_id,) = conn.execute(
            "insert into ingest_runs (mode, window_start, window_end) values (%s, %s, %s) returning run_id",
            (mode, window_start, window_end),
        ).fetchone()
    return run_id


def succeed_run(
    conn: psycopg.Connection,
    run_id: int,
    fetched: int,
    result: UpsertResult,
    max_updated_seen: datetime | None = None,
) -> None:
    with conn.transaction():
        conn.execute(
            """
            update ingest_runs
            set status = 'succeeded', finished_at = now(), fetched = %s, inserted = %s, updated = %s,
                max_updated_seen = %s
            where run_id = %s
            """,
            (fetched, result.inserted, result.updated, max_updated_seen, run_id),
        )


def fail_run(conn: psycopg.Connection, run_id: int, exc: Exception) -> None:
    with conn.transaction():
        conn.execute(
            "update ingest_runs set status = 'failed', finished_at = now(), error = %s where run_id = %s",
            (f"{type(exc).__name__}: {exc}", run_id),
        )


def _feature_updated(feature: dict[str, Any]) -> datetime | None:
    """properties.updated of a raw feature, or None if it is missing or unusable."""
    try:
        return ms_to_utc(feature["properties"]["updated"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
