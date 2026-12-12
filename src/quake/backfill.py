"""Resumable historical load, one calendar month per window."""

from dataclasses import dataclass
from datetime import date, datetime

import psycopg

from quake.config import Settings
from quake.store import UpsertResult
from quake.usgs import UsgsClient


@dataclass(frozen=True)
class BackfillReport:
    windows_done: int
    windows_skipped: int  # already loaded by an earlier succeeded run
    fetched: int
    result: UpsertResult


def month_windows(start: date, end: date) -> list[tuple[datetime, datetime]]:
    """Split [start, end) at month boundaries into UTC (window_start, window_end) pairs."""
    raise NotImplementedError


def run_backfill(
    conn: psycopg.Connection,
    client: UsgsClient,
    settings: Settings,
    start: date,
    end: date,
    *,
    force: bool = False,
) -> BackfillReport:
    """Load events with origin time in [start, end) and mag >= settings.min_magnitude.

    For each month window: skip it if a succeeded backfill run with the same window exists (unless
    force); otherwise record an ingest_runs row (mode='backfill'), page through USGS with
    starttime/endtime/minmagnitude (no deleted events), upsert each page with keep_raw=False, and mark
    the run succeeded (or failed with the error text, then re-raise). Never sends alerts.
    """
    raise NotImplementedError
