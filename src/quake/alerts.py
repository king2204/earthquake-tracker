"""Pick quakes worth alerting and send each one once per channel."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import psycopg
from psycopg.rows import class_row

from quake.config import Settings
from quake.models import AlertEvent
from quake.notify import Notifier, NotifyError

log = logging.getLogger(__name__)

BANGKOK = {"lat": 13.7563, "lon": 100.5018}  # alert center; alert texts say "km from Bangkok"

CANDIDATES_SQL = """
    with center as (select st_setsrid(st_makepoint(%(lon)s, %(lat)s), 4326)::geography as geom)
    select e.event_id, e.preferred_id, e.time, e.mag, e.mag_type, e.place, e.depth_km,
           st_y(e.geom::geometry) as lat, st_x(e.geom::geometry) as lon,
           st_distance(e.geom, c.geom) / 1000 as distance_km, e.tsunami, e.url
    from earthquakes e, center c
    where e.type = 'earthquake'
      and e.status <> 'deleted'
      and e.mag >= %(min_mag)s
      and e.time between %(since)s and %(now)s
      and st_dwithin(e.geom, c.geom, %(radius_m)s)
      and not exists (select 1 from alert_log a where a.event_id = e.event_id and a.channel = %(channel)s)
    order by e.time, e.event_id
"""


@dataclass(frozen=True)
class AlertReport:
    candidates: dict[str, int] = field(default_factory=dict)  # per channel
    sent: dict[str, int] = field(default_factory=dict)
    failed: dict[str, int] = field(default_factory=dict)


def find_candidates(
    conn: psycopg.Connection, settings: Settings, channel: str, now: datetime
) -> list[AlertEvent]:
    """Stored quakes with type='earthquake', status<>'deleted', mag >= alert_min_magnitude, origin time
    within alert_window_hours of `now`, within alert_radius_km of Bangkok (ST_DWithin on
    geography), and no alert_log row for this channel. Ordered by time."""
    params = {
        **BANGKOK,
        "min_mag": settings.alert_min_magnitude,
        "since": now - timedelta(hours=settings.alert_window_hours),
        "now": now,
        "radius_m": settings.alert_radius_km * 1000,
        "channel": channel,
    }
    with conn.cursor(row_factory=class_row(AlertEvent)) as cur:
        return cur.execute(CANDIDATES_SQL, params).fetchall()


def run_alerts(
    conn: psycopg.Connection,
    settings: Settings,
    notifiers: Sequence[Notifier],
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> AlertReport:
    """For each notifier: find candidates for its channel; unless dry_run, send each and then insert
    (event_id, channel, mag) into alert_log in its own transaction. A failed send is logged and
    counted in `failed`; it never stops the other alerts. The caller exits non-zero if anything failed."""
    now = datetime.now(UTC) if now is None else now
    report = AlertReport()
    for notifier in notifiers:
        channel = notifier.channel
        events = find_candidates(conn, settings, channel, now)
        report.candidates[channel] = len(events)
        report.sent[channel] = report.failed[channel] = 0
        for event in events:
            if dry_run:
                log.info(
                    "dry run: would send %s alert for %s (M%.1f, %.0f km)",
                    channel,
                    event.event_id,
                    event.mag,
                    event.distance_km,
                )
            elif _send(conn, notifier, event):
                report.sent[channel] += 1
            else:
                report.failed[channel] += 1
    return report


def _send(conn: psycopg.Connection, notifier: Notifier, event: AlertEvent) -> bool:
    """Send one alert, then record it. False (logged, not recorded) if the channel failed."""
    try:
        notifier.send(event)
    except NotifyError as exc:
        log.error("%s alert for %s failed: %s", notifier.channel, event.event_id, exc)
        return False
    with conn.transaction():
        conn.execute(
            "insert into alert_log (event_id, channel, mag) values (%s, %s, %s) on conflict do nothing",
            (event.event_id, notifier.channel, event.mag),
        )
    log.info("sent %s alert for %s", notifier.channel, event.event_id)
    return True
