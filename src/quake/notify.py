"""Alert channels: Discord webhook and LINE Messaging API push."""

import time
from collections.abc import Callable
from typing import Protocol

import requests

from quake.config import Settings
from quake.models import AlertEvent


class NotifyError(RuntimeError):
    """A channel refused or failed to deliver a message."""


class Notifier(Protocol):
    channel: str  # 'discord' | 'line' (alert_log.channel)

    def send(self, event: AlertEvent) -> None:
        """Deliver one alert or raise NotifyError."""
        ...


class DiscordNotifier:
    """POST an embed to a Discord webhook. 429 -> wait `retry_after` and retry (max_attempts);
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
        raise NotImplementedError

    def send(self, event: AlertEvent) -> None:
        raise NotImplementedError


class LineNotifier:
    """POST https://api.line.me/v2/bot/message/push with a text message.

    Sends X-Line-Retry-Key = uuid5(NAMESPACE_URL, f"{event_id}:line") so LINE drops a duplicate within
    24 h; HTTP 409 (already accepted) counts as success; other non-2xx -> NotifyError.
    """

    channel = "line"

    def __init__(self, token: str, user_id: str, *, session: requests.Session | None = None) -> None:
        raise NotImplementedError

    def send(self, event: AlertEvent) -> None:
        raise NotImplementedError


def build_notifiers(settings: Settings) -> list[Notifier]:
    """Notifiers for every channel that has credentials; log a warning for each one that doesn't."""
    raise NotImplementedError
