import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

import pytest
import requests
import responses
from pydantic import SecretStr

from quake.config import Settings
from quake.models import AlertEvent
from quake.notify import (
    LINE_PUSH_URL,
    TIMEOUT_S,
    DiscordNotifier,
    LineNotifier,
    NotifyError,
    build_notifiers,
    format_text,
)

WEBHOOK = "https://discord.com/api/webhooks/123/webhook-secret"


def make_event(event_id: str = "us7000abcd", **changes) -> AlertEvent:
    fields = {
        "event_id": event_id,
        "preferred_id": event_id,
        "time": datetime(2026, 12, 12, 7, 3, tzinfo=UTC),
        "mag": 5.6,
        "mag_type": "mww",
        "place": "52 km NNE of Mandalay, Myanmar",
        "depth_km": 10.0,
        "lat": 22.4,
        "lon": 96.3,
        "distance_km": 612.4,
        "tsunami": False,
        "url": None,
    }
    return AlertEvent(**(fields | changes))


@pytest.fixture
def mocked() -> Iterator[responses.RequestsMock]:
    with responses.RequestsMock() as rsps:
        yield rsps


def test_discord_posts_alert_text_without_mentions(mocked: responses.RequestsMock) -> None:
    mocked.post(WEBHOOK, status=204)

    DiscordNotifier(WEBHOOK).send(make_event())

    request = mocked.calls[0].request
    assert json.loads(request.body) == {
        "content": format_text(make_event()),
        "allowed_mentions": {"parse": []},
    }
    assert request.req_kwargs["timeout"] == TIMEOUT_S


def test_discord_waits_retry_after_on_429_then_succeeds(mocked: responses.RequestsMock) -> None:
    mocked.post(WEBHOOK, status=429, json={"message": "You are being rate limited.", "retry_after": 0.25})
    mocked.post(WEBHOOK, status=204)
    sleeps: list[float] = []

    DiscordNotifier(WEBHOOK, sleep=sleeps.append).send(make_event())

    assert len(mocked.calls) == 2
    assert sleeps == [0.25]


def test_discord_gives_up_after_max_attempts(mocked: responses.RequestsMock) -> None:
    mocked.post(WEBHOOK, status=429, json={"retry_after": 1.5})
    sleeps: list[float] = []

    with pytest.raises(NotifyError, match="429"):
        DiscordNotifier(WEBHOOK, max_attempts=3, sleep=sleeps.append).send(make_event())

    assert len(mocked.calls) == 3
    assert sleeps == [1.5, 1.5]  # no pointless wait after the last attempt


def test_discord_retry_after_longer_than_a_minute_fails_without_waiting(
    mocked: responses.RequestsMock,
) -> None:
    mocked.post(WEBHOOK, status=429, json={"retry_after": 1800.0, "global": True})
    sleeps: list[float] = []

    with pytest.raises(NotifyError, match="429"):
        DiscordNotifier(WEBHOOK, sleep=sleeps.append).send(make_event())

    assert len(mocked.calls) == 1
    assert sleeps == []


def test_discord_429_without_retry_after_fails_without_waiting(mocked: responses.RequestsMock) -> None:
    mocked.post(WEBHOOK, status=429, body="<html>Access denied</html>", content_type="text/html")
    sleeps: list[float] = []

    with pytest.raises(NotifyError, match=r"429: <html>Access denied"):
        DiscordNotifier(WEBHOOK, sleep=sleeps.append).send(make_event())

    assert len(mocked.calls) == 1
    assert sleeps == []


def test_discord_404_is_webhook_not_found(mocked: responses.RequestsMock) -> None:
    mocked.post(WEBHOOK, status=404, json={"message": "Unknown Webhook", "code": 10015})

    with pytest.raises(NotifyError, match="webhook not found"):
        DiscordNotifier(WEBHOOK).send(make_event())


def test_discord_other_error_has_status_and_body_excerpt(mocked: responses.RequestsMock) -> None:
    mocked.post(WEBHOOK, status=400, json={"message": "Cannot send an empty message", "code": 50006})

    with pytest.raises(NotifyError, match=r"400.*Cannot send an empty message"):
        DiscordNotifier(WEBHOOK).send(make_event())

    assert len(mocked.calls) == 1


def test_network_error_becomes_notify_error_without_the_webhook_url(mocked: responses.RequestsMock) -> None:
    mocked.post(WEBHOOK, body=requests.ConnectionError(f"Max retries exceeded with url: {WEBHOOK}"))

    with pytest.raises(NotifyError, match="ConnectionError") as caught:
        DiscordNotifier(WEBHOOK).send(make_event())

    assert "webhook-secret" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_line_push_payload_and_deterministic_retry_key(mocked: responses.RequestsMock) -> None:
    mocked.post(LINE_PUSH_URL, status=200, json={})
    line = LineNotifier("TOKEN", "U123")

    line.send(make_event("us1"))
    line.send(make_event("us1"))  # e.g. the next hourly run retrying an unrecorded alert
    line.send(make_event("us2"))

    keys = [call.request.headers["X-Line-Retry-Key"] for call in mocked.calls]
    assert keys[0] == keys[1] == str(uuid5(NAMESPACE_URL, "us1:line"))
    assert keys[2] == str(uuid5(NAMESPACE_URL, "us2:line")) != keys[0]
    first = mocked.calls[0].request
    assert first.headers["Authorization"] == "Bearer TOKEN"
    assert json.loads(first.body) == {
        "to": "U123",
        "messages": [{"type": "text", "text": format_text(make_event("us1"))}],
    }
    assert first.req_kwargs["timeout"] == TIMEOUT_S


def test_line_409_already_accepted_is_success(mocked: responses.RequestsMock) -> None:
    mocked.post(LINE_PUSH_URL, status=409, json={"message": "The retry key is already accepted"})

    LineNotifier("TOKEN", "U123").send(make_event())

    assert len(mocked.calls) == 1


def test_line_error_raises_without_leaking_the_token(mocked: responses.RequestsMock) -> None:
    mocked.post(LINE_PUSH_URL, status=401, json={"message": "Authentication failed"})

    with pytest.raises(NotifyError, match=r"401.*Authentication failed") as caught:
        LineNotifier("line-secret", "U123").send(make_event())

    assert "line-secret" not in str(caught.value)


def test_line_timeout_becomes_notify_error(mocked: responses.RequestsMock) -> None:
    mocked.post(LINE_PUSH_URL, body=requests.Timeout("read timed out"))

    with pytest.raises(NotifyError, match="line request failed: Timeout"):
        LineNotifier("TOKEN", "U123").send(make_event())


def test_line_text_is_capped_at_5000_characters(mocked: responses.RequestsMock) -> None:
    mocked.post(LINE_PUSH_URL, status=200, json={})

    LineNotifier("TOKEN", "U123").send(make_event(place="x" * 6000))

    text = json.loads(mocked.calls[0].request.body)["messages"][0]["text"]
    assert len(text) == 5000


def test_build_notifiers_without_credentials_warns_for_each_channel(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="quake.notify"):
        assert build_notifiers(settings) == []

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert "discord" in warnings[0] and "line" in warnings[1]


def test_build_notifiers_skips_line_without_user_id(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    configured = settings.model_copy(
        update={
            "discord_webhook_url": SecretStr(WEBHOOK),
            "line_channel_access_token": SecretStr("line-secret"),
        }
    )

    with caplog.at_level(logging.WARNING, logger="quake.notify"):
        notifiers = build_notifiers(configured)

    assert [type(n) for n in notifiers] == [DiscordNotifier]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "LINE_USER_ID" in warnings[0]
    assert "webhook-secret" not in caplog.text and "line-secret" not in caplog.text


def test_build_notifiers_with_every_credential(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    configured = settings.model_copy(
        update={
            "discord_webhook_url": SecretStr(WEBHOOK),
            "line_channel_access_token": SecretStr("line-secret"),
            "line_user_id": "U123",
        }
    )

    with caplog.at_level(logging.WARNING, logger="quake.notify"):
        notifiers = build_notifiers(configured)

    assert [n.channel for n in notifiers] == ["discord", "line"]
    assert caplog.records == []
