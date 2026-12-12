"""Alert channels: Discord webhook and LINE Messaging API push."""

import logging
import time
from collections.abc import Callable
from datetime import timedelta, timezone
from typing import Any, Protocol
from uuid import NAMESPACE_URL, uuid5

import requests

from quake.config import Settings
from quake.models import AlertEvent

log = logging.getLogger(__name__)

LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"
LINE_MAX_CHARS = 5000  # LINE text message limit
DISCORD_MAX_CHARS = 2000  # Discord message content limit
TIMEOUT_S = 10.0
MAX_RETRY_AFTER_S = 60.0  # a longer rate-limit wait is left to the next hourly run
THAI_TIME = timezone(timedelta(hours=7))  # Thailand has no daylight saving time
EVENT_PAGE_URL = "https://earthquake.usgs.gov/earthquakes/eventpage/{}"


class NotifyError(RuntimeError):
    """A channel refused or failed to deliver a message."""


class Notifier(Protocol):
    channel: str  # 'discord' | 'line' (alert_log.channel)

    def send(self, event: AlertEvent) -> None:
        """Deliver one alert or raise NotifyError."""
        ...


class DiscordNotifier:
    """POST the alert text to a Discord webhook. 429 -> wait `retry_after` and retry (max_attempts);
    404 -> NotifyError('webhook not found'); other non-2xx -> NotifyError with status and body."""

    channel = "discord"

    def __init__(
        self,
        webhook_url: str,
        *,
        session: requests.Session | None = None,
        max_attempts: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._webhook_url = webhook_url
        self._session = session or requests.Session()
        self._max_attempts = max_attempts
        self._sleep = sleep

    def send(self, event: AlertEvent) -> None:
        payload = {"content": _text(event, DISCORD_MAX_CHARS), "allowed_mentions": {"parse": []}}
        attempt = 1
        while True:
            resp = _post(self._session, self._webhook_url, self.channel, json=payload)
            delay = _retry_after(resp) if resp.status_code == 429 else None
            if delay is None or delay > MAX_RETRY_AFTER_S or attempt >= self._max_attempts:
                break
            log.warning("discord rate limited; retrying in %.2f s", delay)
            self._sleep(delay)
            attempt += 1
        if resp.status_code == 404:
            raise NotifyError("discord webhook not found")
        if not resp.ok:
            raise NotifyError(f"discord returned HTTP {resp.status_code}: {_excerpt(resp)}")


class LineNotifier:
    """POST https://api.line.me/v2/bot/message/push with a text message.

    Sends X-Line-Retry-Key = uuid5(NAMESPACE_URL, f"{event_id}:line") so LINE drops a duplicate within
    24 h; HTTP 409 (already accepted) counts as success; other non-2xx -> NotifyError.
    """

    channel = "line"

    def __init__(self, token: str, user_id: str, *, session: requests.Session | None = None) -> None:
        self._token = token
        self._user_id = user_id
        self._session = session or requests.Session()

    def send(self, event: AlertEvent) -> None:
        resp = _post(
            self._session,
            LINE_PUSH_URL,
            self.channel,
            headers={
                "Authorization": f"Bearer {self._token}",
                "X-Line-Retry-Key": str(uuid5(NAMESPACE_URL, f"{event.event_id}:line")),
            },
            json={"to": self._user_id, "messages": [{"type": "text", "text": _text(event, LINE_MAX_CHARS)}]},
        )
        if resp.status_code == 409:
            log.info("line had already accepted the alert for %s", event.event_id)
        elif not resp.ok:
            raise NotifyError(f"line returned HTTP {resp.status_code}: {_excerpt(resp)}")


def build_notifiers(settings: Settings) -> list[Notifier]:
    """Notifiers for every channel that has credentials; log a warning for each one that doesn't."""
    notifiers: list[Notifier] = []
    if settings.discord_webhook_url:
        notifiers.append(DiscordNotifier(settings.discord_webhook_url.get_secret_value()))
    else:
        log.warning("discord alerts are off: DISCORD_WEBHOOK_URL is not set")
    if settings.line_channel_access_token and settings.line_user_id:
        token = settings.line_channel_access_token.get_secret_value()
        notifiers.append(LineNotifier(token, settings.line_user_id))
    else:
        log.warning("line alerts are off: LINE_CHANNEL_ACCESS_TOKEN and LINE_USER_ID must both be set")
    return notifiers


def format_text(event: AlertEvent) -> str:
    """Short human message: magnitude, place, distance from Bangkok, depth, Thai time (UTC+7), link."""
    place = event.place or _coordinates(event.lat, event.lon)
    depth = "depth unknown" if event.depth_km is None else f"depth {event.depth_km:.0f} km"
    lines = [
        f"M{event.mag:.1f} earthquake — {place}",
        f"{event.distance_km:,.0f} km from Bangkok · {depth}",
        f"{event.time.astimezone(THAI_TIME):%Y-%m-%d %H:%M} Thai time (UTC+7)",
        event.url or EVENT_PAGE_URL.format(event.preferred_id),
    ]
    if event.tsunami:
        lines.insert(1, "USGS tsunami flag is set: check official tsunami warnings")
    return "\n".join(lines)


def _text(event: AlertEvent, max_chars: int) -> str:
    return format_text(event)[:max_chars]


def _coordinates(lat: float, lon: float) -> str:
    return f"{abs(lat):.2f}°{'N' if lat >= 0 else 'S'} {abs(lon):.2f}°{'E' if lon >= 0 else 'W'}"


def _post(session: requests.Session, url: str, channel: str, **kwargs: Any) -> requests.Response:
    """POST with a timeout; a network failure becomes NotifyError."""
    try:
        return session.post(url, timeout=TIMEOUT_S, **kwargs)
    except requests.RequestException as exc:
        # Only the type name: the message (and a chained cause) can contain the webhook URL, a secret.
        raise NotifyError(f"{channel} request failed: {type(exc).__name__}") from None


def _retry_after(resp: requests.Response) -> float | None:
    """Seconds a Discord 429 asks us to wait, or None if the body has no usable `retry_after`."""
    try:
        return float(resp.json()["retry_after"])
    except (ValueError, KeyError, TypeError):
        return None


def _excerpt(resp: requests.Response, limit: int = 200) -> str:
    return " ".join(resp.text.split())[:limit]
