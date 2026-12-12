"""Client for the USGS FDSN event web service (/query and /count)."""

import logging
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import requests

log = logging.getLogger(__name__)

RETRYABLE_ERRORS = (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)
MAX_RETRY_AFTER_S = 60.0  # a longer wait is left to the next hourly run instead of stalling this one


class UsgsError(RuntimeError):
    """USGS refused the request: a non-retryable HTTP error, or metadata.status != 200 in a 200 response."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # the HTTP status, or metadata.status when HTTP said 200


class UsgsClient:
    """Small client with paging and retries.

    Parameters passed to count()/iter_features() are FDSN query parameters. datetime values are sent as
    UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SS`); USGS ignores fractional seconds anyway.
    """

    def __init__(
        self,
        base_url: str,
        user_agent: str,
        *,
        session: requests.Session | None = None,
        page_size: int = 1000,
        max_attempts: int = 4,
        backoff_s: float = 2.0,
        timeout_s: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self.page_size = page_size
        self.max_attempts = max_attempts
        self.backoff_s = backoff_s
        self.timeout_s = timeout_s
        self.sleep = sleep

    def count(self, **params: Any) -> int:
        """GET /count?format=geojson&... and return its `count`."""
        return int(self._get("count", params)["count"])

    def iter_features(self, **params: Any) -> Iterator[dict[str, Any]]:
        """Yield every GeoJSON feature matching params.

        Pages with format=geojson, orderby=time-asc, limit=page_size, offset=1, 1+page_size, ... and stops
        after a page with fewer than page_size features. Retries connection errors, timeouts, HTTP 429 and
        5xx with exponential backoff (honouring Retry-After). Raises UsgsError for other HTTP errors and for
        a 200 response whose metadata.status is not 200.
        """
        offset = 1  # FDSN offsets are 1-based
        while True:
            page = self._get(
                "query", {**params, "orderby": "time-asc", "limit": self.page_size, "offset": offset}
            )
            features = page["features"]
            yield from features
            if len(features) < self.page_size:
                return
            offset += self.page_size

    def resolve(self, event_id: str) -> str | None:
        """The preferred id USGS files `event_id` under now (GET /query?eventid=...), or None when that
        event is deleted (409) or unknown (404). Other failures raise UsgsError."""
        try:
            return self._get("query", {"eventid": event_id})["id"]
        except UsgsError as exc:
            if exc.status in (404, 409):
                return None
            raise

    def _get(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}/{endpoint}"
        # jsonerror=true makes USGS describe errors in JSON (metadata.status/error) instead of plain text.
        query = {"format": "geojson", "jsonerror": "true", **{k: _format(v) for k, v in params.items()}}
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self.session.get(url, params=query, timeout=self.timeout_s)
            except RETRYABLE_ERRORS as exc:
                if attempt >= self.max_attempts:
                    raise
                self._wait(attempt, None, f"{type(exc).__name__}: {exc}")
                continue
            if response.status_code == 429 or response.status_code >= 500:
                retry_after = _retry_after(response)
                if retry_after is not None and retry_after > MAX_RETRY_AFTER_S:
                    raise UsgsError(
                        f"USGS /{endpoint} HTTP {response.status_code} asks to wait {retry_after:.0f} s; "
                        "leaving it to the next run",
                        response.status_code,
                    )
                if attempt >= self.max_attempts:
                    raise UsgsError(
                        f"USGS /{endpoint} still failing after {attempt} attempts: "
                        f"HTTP {response.status_code} {_error_text(response)}",
                        response.status_code,
                    )
                self._wait(attempt, retry_after, f"HTTP {response.status_code}")
                continue
            if response.status_code != 200:
                raise UsgsError(
                    f"USGS /{endpoint} HTTP {response.status_code}: {_error_text(response)} ({response.url})",
                    response.status_code,
                )
            try:
                body = response.json()
            except ValueError:  # a cut-off body, or an HTML page a proxy served with 200
                if attempt >= self.max_attempts:
                    raise UsgsError(
                        f"USGS /{endpoint} kept returning a body that is not JSON ({response.url})", 200
                    ) from None
                self._wait(attempt, None, "body is not JSON")
                continue
            metadata = body.get("metadata") or {}
            if metadata.get("status", 200) != 200:
                raise UsgsError(
                    f"USGS /{endpoint} status {metadata['status']}: {metadata.get('error')} ({response.url})",
                    metadata["status"],
                )
            return body

    def _wait(self, attempt: int, retry_after: float | None, reason: str) -> None:
        delay = retry_after if retry_after is not None else self.backoff_s * 2 ** (attempt - 1)
        log.warning(
            "USGS request failed (%s), attempt %d/%d; retrying in %.1f s",
            reason,
            attempt,
            self.max_attempts,
            delay,
        )
        self.sleep(delay)


def _format(value: Any) -> Any:
    """FDSN wants UTC times without fractions and lowercase booleans."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC)
        return value.strftime("%Y-%m-%dT%H:%M:%S")
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _retry_after(response: requests.Response) -> float | None:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP date), if it has a usable one."""
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _error_text(response: requests.Response) -> str:
    """The USGS error message from a jsonerror body, else the start of the raw body."""
    try:
        return str(response.json()["metadata"]["error"])
    except (ValueError, KeyError, TypeError):
        return response.text[:300]
