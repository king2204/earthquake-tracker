from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
import requests
import responses
from responses import matchers

from quake.usgs import UsgsClient, UsgsError

BASE = "https://earthquake.usgs.gov/fdsnws/event/1"
QUERY = f"{BASE}/query"


@pytest.fixture
def mocked() -> Iterator[responses.RequestsMock]:
    with responses.RequestsMock() as rsps:
        yield rsps


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def client(sleeps: list[float]) -> UsgsClient:
    return UsgsClient(BASE, "quake-test/1.0", sleep=sleeps.append)


def test_count_sends_geojson_jsonerror_and_utc_times(mocked, client: UsgsClient) -> None:
    bangkok = timezone(timedelta(hours=7))
    mocked.get(
        f"{BASE}/count",
        json={"count": 2140, "maxAllowed": 20000},
        match=[
            matchers.query_param_matcher(
                {
                    "format": "geojson",
                    "jsonerror": "true",
                    "starttime": "2026-11-01T00:00:00",
                    "minmagnitude": 4.5,
                }
            )
        ],
    )

    assert (
        client.count(starttime=datetime(2026, 11, 1, 7, 0, 0, 123456, tzinfo=bangkok), minmagnitude=4.5)
        == 2140
    )
    request = mocked.calls[0].request
    assert request.headers["User-Agent"] == "quake-test/1.0"
    assert request.req_kwargs["timeout"] == 60.0


def test_count_metadata_error_raises(mocked, client: UsgsClient) -> None:
    # USGS answers a bad /count request with HTTP 200 and the error in metadata (seen live).
    mocked.get(f"{BASE}/count", json={"metadata": {"status": 400, "error": 'Bad starttime value "x".'}})

    with pytest.raises(UsgsError, match="Bad starttime"):
        client.count(starttime="x")


def test_iter_features_pages_until_a_short_page(mocked, sleeps: list[float], usgs_json) -> None:
    features = usgs_json("query_page.json")["features"]
    params = {
        "format": "geojson",
        "jsonerror": "true",
        "updatedafter": "2026-12-01T00:00:00",
        "includedeleted": "true",
        "orderby": "time-asc",
        "limit": 2,
    }
    for offset, page in ((1, features[:2]), (3, features[2:])):
        mocked.get(
            QUERY,
            json={"metadata": {"status": 200}, "features": page},
            match=[matchers.query_param_matcher({**params, "offset": offset})],
        )
    client = UsgsClient(BASE, "quake-test/1.0", page_size=2, sleep=sleeps.append)

    got = list(client.iter_features(updatedafter=datetime(2026, 12, 1, tzinfo=UTC), includedeleted=True))

    assert [f["id"] for f in got] == [f["id"] for f in features]
    assert [call.request.params["offset"] for call in mocked.calls] == ["1", "3"]


def test_metadata_status_error_in_200_response_raises(mocked, client: UsgsClient, usgs_json) -> None:
    mocked.get(QUERY, json=usgs_json("error_limit.json"))

    with pytest.raises(UsgsError, match="exceeds search limit"):
        list(client.iter_features(starttime="2025-01-01"))
    assert len(mocked.calls) == 1


def test_http_400_raises_without_retry(mocked, client: UsgsClient, sleeps: list[float], usgs_json) -> None:
    mocked.get(QUERY, status=400, json=usgs_json("error_limit.json"))

    with pytest.raises(UsgsError, match=r"HTTP 400.*exceeds search limit"):
        list(client.iter_features(starttime="2025-01-01"))
    assert len(mocked.calls) == 1
    assert sleeps == []


def test_5xx_then_200_retries_once(mocked, client: UsgsClient, sleeps: list[float], usgs_json) -> None:
    mocked.get(QUERY, status=503, body="Service Unavailable")
    mocked.get(QUERY, json=usgs_json("query_page.json"))

    got = list(client.iter_features(starttime="2026-11-01"))

    assert len(got) == 3
    assert len(mocked.calls) == 2
    assert sleeps == [2.0]


def test_429_honours_retry_after_seconds(mocked, client: UsgsClient, sleeps: list[float], usgs_json) -> None:
    mocked.get(QUERY, status=429, headers={"Retry-After": "7"})
    mocked.get(QUERY, json=usgs_json("query_page.json"))

    assert len(list(client.iter_features(starttime="2026-11-01"))) == 3
    assert len(mocked.calls) == 2
    assert sleeps == [7.0]


def test_retry_after_longer_than_a_minute_fails_without_waiting(
    mocked, client: UsgsClient, sleeps: list[float]
) -> None:
    mocked.get(QUERY, status=429, headers={"Retry-After": "3600"})

    with pytest.raises(UsgsError, match="asks to wait 3600 s") as exc:
        list(client.iter_features(starttime="2026-11-01"))

    assert exc.value.status == 429
    assert len(mocked.calls) == 1
    assert sleeps == []


def test_non_json_200_body_is_retried(mocked, client: UsgsClient, sleeps: list[float], usgs_json) -> None:
    mocked.get(QUERY, body="<html>maintenance</html>", content_type="text/html")
    mocked.get(QUERY, json=usgs_json("query_page.json"))

    assert len(list(client.iter_features(starttime="2026-11-01"))) == 3
    assert len(mocked.calls) == 2
    assert sleeps == [2.0]


def test_non_json_200_body_fails_after_max_attempts(mocked, sleeps: list[float]) -> None:
    mocked.get(QUERY, body='{"type": "FeatureCollection", "feat', content_type="application/json")
    client = UsgsClient(BASE, "quake-test/1.0", max_attempts=2, sleep=sleeps.append)

    with pytest.raises(UsgsError, match="not JSON"):
        list(client.iter_features(starttime="2026-11-01"))

    assert len(mocked.calls) == 2


def test_429_honours_retry_after_http_date(
    mocked, client: UsgsClient, sleeps: list[float], usgs_json
) -> None:
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    mocked.get(QUERY, status=429, headers={"Retry-After": later})
    mocked.get(QUERY, json=usgs_json("query_page.json"))

    list(client.iter_features(starttime="2026-11-01"))

    assert len(mocked.calls) == 2
    assert sleeps == [pytest.approx(30, abs=2)]


@pytest.mark.parametrize("error", [requests.ConnectionError("reset"), requests.ReadTimeout("slow")])
def test_connection_errors_and_timeouts_are_retried(
    mocked, client: UsgsClient, sleeps: list[float], usgs_json, error: Exception
) -> None:
    mocked.get(QUERY, body=error)
    mocked.get(QUERY, json=usgs_json("query_page.json"))

    assert len(list(client.iter_features(starttime="2026-11-01"))) == 3
    assert len(mocked.calls) == 2
    assert sleeps == [2.0]


def test_gives_up_after_max_attempts_with_exponential_backoff(mocked, sleeps: list[float]) -> None:
    mocked.get(QUERY, status=500, body="boom")
    client = UsgsClient(BASE, "quake-test/1.0", max_attempts=3, sleep=sleeps.append)

    with pytest.raises(UsgsError, match="after 3 attempts: HTTP 500"):
        list(client.iter_features(starttime="2026-11-01"))
    assert len(mocked.calls) == 3
    assert sleeps == [2.0, 4.0]


def test_network_error_is_reraised_after_max_attempts(mocked, sleeps: list[float]) -> None:
    mocked.get(QUERY, body=requests.ConnectionError("down"))
    client = UsgsClient(BASE, "quake-test/1.0", max_attempts=2, sleep=sleeps.append)

    with pytest.raises(requests.ConnectionError):
        list(client.iter_features(starttime="2026-11-01"))
    assert len(mocked.calls) == 2


def test_resolve_returns_the_id_usgs_files_an_id_under(mocked, client: UsgsClient, usgs_json) -> None:
    mocked.get(
        QUERY,
        json=usgs_json("eventid_us7000u5s8.json"),
        match=[
            matchers.query_param_matcher({"format": "geojson", "jsonerror": "true", "eventid": "us7000u5s8"})
        ],
    )

    assert client.resolve("us7000u5s8") == "aka2026ynkfsm"


@pytest.mark.parametrize(
    ("event_id", "fixture"),
    [("nn00927680", "eventid_deleted.json"), ("xx0000000000", "eventid_unknown.json")],
)
def test_resolve_deleted_or_unknown_is_none(
    mocked, client: UsgsClient, usgs_json, event_id: str, fixture: str
) -> None:
    mocked.get(QUERY, json=usgs_json(fixture))  # HTTP 200 with metadata.status 409 / 404, as seen live

    assert client.resolve(event_id) is None
    assert len(mocked.calls) == 1


def test_resolve_http_404_is_none(mocked, client: UsgsClient) -> None:
    mocked.get(QUERY, status=404, body="Not Found")

    assert client.resolve("xx0000000000") is None


def test_resolve_other_errors_raise(mocked, client: UsgsClient, usgs_json) -> None:
    mocked.get(QUERY, status=400, json=usgs_json("error_limit.json"))

    with pytest.raises(UsgsError) as raised:
        client.resolve("us7000u5s8")
    assert raised.value.status == 400
