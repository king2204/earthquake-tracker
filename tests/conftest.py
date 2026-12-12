"""Shared pytest fixtures.

Integration tests need TEST_DATABASE_URL: a disposable PostGIS database whose name contains "test".
Its public schema is rebuilt and migrated once per session; every test then runs inside a transaction
that is always rolled back, so tests never see each other's rows. Inside that transaction SQL now() is
frozen at the test's start, so pass explicit timestamps when time matters.
"""

import json
import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from pydantic import SecretStr

from quake import db
from quake.config import Settings

FIXTURES = Path(__file__).parent / "fixtures"
APP_ENV_PREFIXES = ("DATABASE_URL", "DISCORD_", "LINE_", "ALERT_", "USGS_", "MIN_MAGNITUDE", "USER_AGENT")


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Never read the developer's .env or real credentials: no app variables, empty working dir."""
    for key in list(os.environ):
        if key.upper().startswith(APP_ENV_PREFIXES):
            monkeypatch.delenv(key)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def usgs_json() -> Callable[[str], dict[str, Any]]:
    """Load a saved USGS response, e.g. usgs_json("query_page.json")."""
    return lambda name: json.loads((FIXTURES / name).read_text())


@pytest.fixture
def settings() -> Settings:
    """Default settings with no alert channels configured; vary with settings.model_copy(update=...)."""
    return Settings(database_url=SecretStr("postgresql://unused@localhost/unused"), _env_file=None)


@pytest.fixture(scope="session")
def database_url() -> str:
    """URL of the test database, reset and migrated once per session."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("TEST_DATABASE_URL must be set in CI")
        pytest.skip("TEST_DATABASE_URL is not set (see README: Running tests)")
    with db.connect(url) as conn:
        if "test" not in conn.info.dbname:
            pytest.fail(f"refusing to reset {conn.info.dbname!r}: test database names contain 'test'")
        conn.execute("drop schema if exists public cascade")
        conn.execute("create schema public")
        db.migrate(conn)
    return url


@pytest.fixture
def conn(database_url: str) -> Iterator[psycopg.Connection]:
    """A connection whose work is always rolled back. Code under test that opens
    `conn.transaction()` gets a savepoint inside this transaction."""
    with db.connect(database_url) as connection, connection.transaction(force_rollback=True):
        yield connection


@pytest.fixture
def insert_quake(conn: psycopg.Connection) -> Callable[..., str]:
    """Insert one earthquakes row (and its alias) directly, without store.py. Returns the event_id."""

    def _insert(
        event_id: str = "us7000test",
        *,
        time: datetime | None = None,
        updated: datetime | None = None,
        mag: float | None = 5.5,
        lat: float = 19.0,
        lon: float = 96.0,
        depth_km: float | None = 10.0,
        place: str | None = "20 km N of Testville, Myanmar",
        status: str = "reviewed",
        type: str = "earthquake",
        tsunami: bool = False,
    ) -> str:
        time = time or datetime.now(UTC)
        conn.execute(
            """
            insert into earthquakes (event_id, preferred_id, ids, time, updated, mag, mag_type, place,
                status, type, tsunami, depth_km, geom, url, title)
            values (%(id)s, %(id)s, array[%(id)s], %(time)s, %(updated)s, %(mag)s, 'mww', %(place)s,
                %(status)s, %(type)s, %(tsunami)s, %(depth_km)s,
                st_setsrid(st_makepoint(%(lon)s, %(lat)s), 4326)::geography, %(url)s, %(title)s)
            """,
            {
                "id": event_id,
                "time": time,
                "updated": updated or time,
                "mag": mag,
                "place": place,
                "status": status,
                "type": type,
                "tsunami": tsunami,
                "depth_km": depth_km,
                "lon": lon,
                "lat": lat,
                "url": f"https://earthquake.usgs.gov/earthquakes/eventpage/{event_id}",
                "title": f"M {mag} - {place}",
            },
        )
        conn.execute("insert into event_aliases (alias_id, event_id) values (%s, %s)", (event_id, event_id))
        return event_id

    return _insert
