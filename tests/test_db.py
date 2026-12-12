import psycopg

from quake import db


def test_migrate_is_idempotent(conn: psycopg.Connection) -> None:
    assert db.migrate(conn) == []  # the session fixture already applied everything
    tables = {
        row[0]
        for row in conn.execute(
            "select table_name from information_schema.tables where table_schema = 'public'"
        )
    }
    assert {
        "earthquakes",
        "event_aliases",
        "earthquake_revisions",
        "raw_events",
        "ingest_runs",
        "alert_log",
        "schema_migrations",
    } <= tables


def test_postgis_distance_from_bangkok(conn: psycopg.Connection, insert_quake) -> None:
    insert_quake("near", lat=16.0, lon=100.5)  # about 250 km north of Bangkok
    insert_quake("far", lat=35.7, lon=139.7)  # Tokyo, about 4,600 km away
    rows = conn.execute(
        """
        select event_id from earthquakes
        where st_dwithin(geom, st_setsrid(st_makepoint(100.5018, 13.7563), 4326)::geography, 1000000)
        """
    ).fetchall()
    assert rows == [("near",)]
