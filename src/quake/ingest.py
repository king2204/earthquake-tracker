"""Hourly incremental ingestion driven by USGS `updated` times."""

from dataclasses import dataclass
from datetime import datetime, timedelta

import psycopg

from quake.config import Settings
from quake.store import UpsertResult
from quake.usgs import UsgsClient

OVERLAP = timedelta(minutes=15)  # re-read a little before the watermark; writes are idempotent
FIRST_RUN_LOOKBACK = timedelta(days=1)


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
    raise NotImplementedError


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
    succeeded with counts and max_updated_seen = max `updated` over ALL fetched features (previous
    watermark if none). On any error mark the run failed with the error text and re-raise.
    """
    raise NotImplementedError
