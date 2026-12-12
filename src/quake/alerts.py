"""Pick quakes worth alerting and send each one once per channel."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

import psycopg

from quake.config import Settings
from quake.models import AlertEvent
from quake.notify import Notifier


@dataclass(frozen=True)
class AlertReport:
    candidates: dict[str, int] = field(default_factory=dict)  # per channel
    sent: dict[str, int] = field(default_factory=dict)
    failed: dict[str, int] = field(default_factory=dict)


def find_candidates(
    conn: psycopg.Connection, settings: Settings, channel: str, now: datetime
) -> list[AlertEvent]:
    """Stored quakes with type='earthquake', status<>'deleted', mag >= alert_min_magnitude, origin time
    within alert_window_hours of `now`, within alert_radius_km of the alert center (ST_DWithin on
    geography), and no alert_log row for this channel. Ordered by time."""
    raise NotImplementedError


def format_text(event: AlertEvent) -> str:
    """Short human message: magnitude, place, distance from Bangkok, depth, Thai time (UTC+7), link."""
    raise NotImplementedError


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
    raise NotImplementedError
