"""Resumable historical load, one calendar month per window."""

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime

import psycopg

from quake.config import Settings
from quake.ingest import fail_run, load_pages, start_run, succeed_run
from quake.store import UpsertResult
from quake.usgs import UsgsClient

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BackfillReport:
    windows_done: int
    windows_skipped: int  # already loaded by an earlier succeeded run
    fetched: int
    result: UpsertResult


def month_windows(start: date, end: date) -> list[tuple[datetime, datetime]]:
    """Split [start, end) at month boundaries into UTC (window_start, window_end) pairs."""
    windows = []
    day = start
    while day < end:
        next_month = date(day.year + day.month // 12, day.month % 12 + 1, 1)
        stop = min(next_month, end)
        windows.append((_midnight_utc(day), _midnight_utc(stop)))
        day = stop
    return windows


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
    windows = month_windows(start, end)
    done = set() if force else _succeeded_windows(conn)
    loaded = skipped = fetched = 0
    total = UpsertResult()
    for n, (window_start, window_end) in enumerate(windows, 1):
        label = f"backfill {n}/{len(windows)} [{window_start:%Y-%m-%d}, {window_end:%Y-%m-%d})"
        if (window_start, window_end) in done:
            log.info("%s: already loaded, skipping", label)
            skipped += 1
            continue
        run_id = start_run(conn, "backfill", window_start, window_end)
        try:
            count, result, _ = load_pages(
                conn,
                client,
                min_mag=settings.min_magnitude,
                keep_raw=False,
                starttime=window_start,
                endtime=window_end,
                minmagnitude=settings.min_magnitude,
            )
        except Exception as exc:
            fail_run(conn, run_id, exc)
            raise
        succeed_run(conn, run_id, count, result)
        log.info("%s: fetched %d, inserted %d, updated %d", label, count, result.inserted, result.updated)
        loaded += 1
        fetched += count
        total += result
    return BackfillReport(loaded, skipped, fetched, total)


def _midnight_utc(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _succeeded_windows(conn: psycopg.Connection) -> set[tuple[datetime, datetime]]:
    rows = conn.execute(
        "select window_start, window_end from ingest_runs where mode = 'backfill' and status = 'succeeded'"
    ).fetchall()
    return {(window_start, window_end) for window_start, window_end in rows}
