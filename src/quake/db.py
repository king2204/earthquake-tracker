"""Database connection and migrations."""

from pathlib import Path

import psycopg

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def connect(database_url: str) -> psycopg.Connection:
    """Open an autocommit connection; write paths group statements with `with conn.transaction()`.

    search_path also includes `extensions`, where Supabase keeps PostGIS.
    """
    conn = psycopg.connect(database_url, autocommit=True)
    conn.execute("set search_path = public, extensions")
    return conn


def migrate(conn: psycopg.Connection, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending *.sql files in name order, each in its own transaction. Return the names applied."""
    conn.execute(
        "create table if not exists schema_migrations ("
        " version text primary key, applied_at timestamptz not null default now())"
    )
    done = {row[0] for row in conn.execute("select version from schema_migrations")}
    applied = []
    for path in sorted(migrations_dir.glob("*.sql")):
        if path.name in done:
            continue
        with conn.transaction():
            conn.execute(path.read_text())
            conn.execute("insert into schema_migrations (version) values (%s)", (path.name,))
        applied.append(path.name)
    return applied
