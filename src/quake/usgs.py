"""Client for the USGS FDSN event web service (/query and /count)."""

import time
from collections.abc import Callable, Iterator
from typing import Any

import requests


class UsgsError(RuntimeError):
    """USGS refused the request: a non-retryable HTTP error, or metadata.status != 200 in a 200 response."""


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
        raise NotImplementedError

    def count(self, **params: Any) -> int:
        """GET /count?format=geojson&... and return its `count`."""
        raise NotImplementedError

    def iter_features(self, **params: Any) -> Iterator[dict[str, Any]]:
        """Yield every GeoJSON feature matching params.

        Pages with format=geojson, orderby=time-asc, limit=page_size, offset=1, 1+page_size, ... and stops
        after a page with fewer than page_size features. Retries connection errors, timeouts, HTTP 429 and
        5xx with exponential backoff (honouring Retry-After). Raises UsgsError for other HTTP errors and for
        a 200 response whose metadata.status is not 200.
        """
        raise NotImplementedError
