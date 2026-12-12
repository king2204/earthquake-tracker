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


def test_every_table_has_row_level_security(conn: psycopg.Connection) -> None:
    unprotected = conn.execute(
        """
        select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = 'public' and c.relkind = 'r' and not c.relrowsecurity
        """
    ).fetchall()
    assert unprotected == []


def test_only_roles_with_a_policy_can_read(conn: psycopg.Connection, insert_quake) -> None:
    """What Supabase's anon role sees vs. the dashboard role set up as in the README."""
    insert_quake("us1")
    conn.execute("create role anon_like")
    conn.execute("create role dashboard_like")
    conn.execute("grant usage on schema public to anon_like, dashboard_like")  # as Supabase grants anon
    conn.execute("grant select on earthquakes to anon_like, dashboard_like")
    conn.execute("create policy dashboard_read on earthquakes for select to dashboard_like using (true)")

    conn.execute("set local role anon_like")
    assert conn.execute("select count(*) from earthquakes").fetchone() == (0,)
    conn.execute("reset role")
    conn.execute("set local role dashboard_like")
    assert conn.execute("select count(*) from earthquakes").fetchone() == (1,)
    conn.execute("reset role")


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
