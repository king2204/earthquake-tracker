"""Read-only SQL behind the dashboard. Every query function takes an open psycopg connection.

Must not import the quake package: Streamlit Community Cloud installs only dashboard/requirements.txt.
Event queries skip deleted events and non-earthquakes (quarry blasts, explosions, ...). Times meant for
display come back as Thai local time (Asia/Bangkok, UTC+7 all year) in columns ending in `_utc7`.
"""

from typing import Any, LiteralString

import pandas as pd
import psycopg
from psycopg.rows import dict_row

BANGKOK = {"lat": 13.7563, "lon": 100.5018}
NEAR_RADIUS_KM = 1000
NEAR_DAYS = 365


def connect(url: str) -> psycopg.Connection:
    """Open a connection for one query; search_path includes `extensions`, where Supabase keeps PostGIS."""
    conn = psycopg.connect(url, autocommit=True)
    conn.execute("set search_path = public, extensions")
    return conn


def _frame(
    conn: psycopg.Connection, sql: LiteralString, params: dict[str, Any] | None = None
) -> pd.DataFrame:
    cur = conn.execute(sql, params)
    return pd.DataFrame(cur.fetchall(), columns=[column.name for column in cur.description])


def kpis(conn: psycopg.Connection) -> dict[str, Any]:
    """Headline numbers. `total` (every stored M2.5+ earthquake) doubles as the empty-database check;
    `last_ingest` is when the last successful hourly run finished (UTC, None if there was none);
    `largest` is the biggest quake of the last 7 days as {mag, place, time_utc7}, or None."""
    cur = conn.cursor(row_factory=dict_row)
    (counts,) = cur.execute(
        """
        select count(*) as total,
               count(*) filter (where time >= now() - interval '24 hours') as last_24h,
               count(*) filter (where time >= now() - interval '7 days') as last_7d,
               (select max(finished_at) from ingest_runs
                where mode = 'incremental' and status = 'succeeded') as last_ingest
        from earthquakes
        where type = 'earthquake' and status <> 'deleted' and mag >= 2.5
        """
    ).fetchall()
    largest = cur.execute(
        """
        select mag::float8 as mag, place, time at time zone 'Asia/Bangkok' as time_utc7
        from earthquakes
        where type = 'earthquake' and status <> 'deleted' and mag >= 2.5
          and time >= now() - interval '7 days'
        order by mag desc, time desc
        limit 1
        """
    ).fetchone()
    return {**counts, "largest": largest}


def recent_events(conn: psycopg.Connection, days: int, min_mag: float) -> pd.DataFrame:
    """Earthquakes of the last `days` days with magnitude >= min_mag, newest first."""
    return _frame(
        conn,
        """
        select event_id, time at time zone 'Asia/Bangkok' as time_utc7, mag::float8 as mag, place, depth_km,
               st_y(geom::geometry) as lat, st_x(geom::geometry) as lon, url
        from earthquakes
        where type = 'earthquake' and status <> 'deleted'
          and time >= now() - make_interval(days => %(days)s) and mag >= %(min_mag)s
        order by time desc
        """,
        {"days": days, "min_mag": min_mag},
    )


def near_bangkok(conn: psycopg.Connection) -> pd.DataFrame:
    """Earthquakes within NEAR_RADIUS_KM of Bangkok in the last NEAR_DAYS days, newest first."""
    return _frame(
        conn,
        """
        with bangkok as (select st_setsrid(st_makepoint(%(lon)s, %(lat)s), 4326)::geography as geog)
        select e.event_id, e.time at time zone 'Asia/Bangkok' as time_utc7, e.mag::float8 as mag, e.place,
               e.depth_km, st_y(e.geom::geometry) as lat, st_x(e.geom::geometry) as lon,
               st_distance(e.geom, b.geog) / 1000 as distance_km, e.url
        from earthquakes e cross join bangkok b
        where e.type = 'earthquake' and e.status <> 'deleted' and e.mag >= 2.5
          and e.time >= now() - make_interval(days => %(days)s)
          and st_dwithin(e.geom, b.geog, %(radius_m)s)
        order by e.time desc
        """,
        {**BANGKOK, "days": NEAR_DAYS, "radius_m": NEAR_RADIUS_KM * 1000.0},
    )


def magnitude_bins(conn: psycopg.Connection) -> pd.DataFrame:
    """Earthquake counts per 0.5 magnitude bin over everything stored; `mag_bin` is the lower edge."""
    return _frame(
        conn,
        """
        select (floor(mag * 2) / 2)::float8 as mag_bin, count(*) as events
        from earthquakes
        where type = 'earthquake' and status <> 'deleted' and mag >= 2.5
        group by 1
        order by 1
        """,
    )


def ingest_runs(conn: psycopg.Connection) -> pd.DataFrame:
    """The 20 most recent pipeline runs, newest first, with error text cut to 200 characters."""
    return _frame(
        conn,
        """
        select run_id, mode, status, started_at at time zone 'Asia/Bangkok' as started_utc7,
               fetched, inserted, updated,
               extract(epoch from finished_at - started_at)::float8 as duration_s,
               left(error, 200) as error
        from ingest_runs
        order by run_id desc
        limit 20
        """,
    )
