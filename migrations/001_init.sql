-- Earthquake Tracker schema.
-- Works on the local postgis/postgis image (PostGIS already in schema public) and on Supabase,
-- where PostGIS must live in schema "extensions". Connections use search_path = public, extensions.
set local search_path = public, extensions;

create schema if not exists extensions;
create extension if not exists postgis with schema extensions;

-- One row per real-world event. event_id is the canonical id: the first USGS id we stored.
-- USGS may later prefer another id for the same event; that one goes in preferred_id and event_aliases.
create table earthquakes (
    event_id        text primary key,
    preferred_id    text not null,
    ids             text[] not null,
    time            timestamptz not null,          -- origin time (UTC)
    updated         timestamptz not null,          -- USGS last update time
    mag             numeric(4, 2),
    mag_type        text,
    place           text,
    status          text not null,                 -- automatic | reviewed | deleted
    type            text not null,                 -- earthquake | explosion | quarry blast | ...
    tsunami         boolean not null default false,
    sig             integer,
    net             text,
    alert           text,                          -- PAGER level: green | yellow | orange | red
    felt            integer,
    depth_km        double precision,
    geom            geography(Point, 4326) not null,
    url             text,
    title           text,
    first_seen_at   timestamptz not null default now(),
    last_changed_at timestamptz not null default now()
);
create index earthquakes_geom_idx on earthquakes using gist (geom);
create index earthquakes_time_idx on earthquakes (time desc);
create index earthquakes_mag_idx on earthquakes (mag);

-- Every USGS preferred id an event has had, pointing at its canonical row. Other associated ids stay in
-- earthquakes.ids only: USGS sometimes lists one live event's id inside another event's ids.
create table event_aliases (
    alias_id text primary key,
    event_id text not null references earthquakes (event_id) on delete cascade
);
create index event_aliases_event_idx on event_aliases (event_id);

-- One row per accepted version of an event (first sighting included).
create table earthquake_revisions (
    event_id    text not null references earthquakes (event_id) on delete cascade,
    updated     timestamptz not null,
    mag         numeric(4, 2),
    mag_type    text,
    status      text not null,
    depth_km    double precision,
    place       text,
    recorded_at timestamptz not null default now(),
    primary key (event_id, updated)
);

-- Raw GeoJSON features from incremental runs only; pruned after 30 days.
create table raw_events (
    event_id   text not null,
    updated    timestamptz not null,
    payload    jsonb not null,
    fetched_at timestamptz not null default now(),
    primary key (event_id, updated)
);

-- One row per pipeline run; incremental runs keep the watermark in max_updated_seen.
create table ingest_runs (
    run_id           bigserial primary key,
    mode             text not null check (mode in ('incremental', 'backfill')),
    window_start     timestamptz,
    window_end       timestamptz,
    started_at       timestamptz not null default now(),
    finished_at      timestamptz,
    status           text not null default 'running' check (status in ('running', 'succeeded', 'failed')),
    fetched          integer not null default 0,
    inserted         integer not null default 0,
    updated          integer not null default 0,
    max_updated_seen timestamptz,
    error            text
);
create index ingest_runs_mode_status_idx on ingest_runs (mode, status, started_at desc);

-- Alerts already sent; the primary key makes each event alert once per channel.
create table alert_log (
    event_id text not null references earthquakes (event_id) on delete cascade,
    channel  text not null check (channel in ('discord', 'line')),
    mag      numeric(4, 2),
    sent_at  timestamptz not null default now(),
    primary key (event_id, channel)
);

-- Read-only role for the dashboard. Run once by hand on Supabase with your own password:
--   create role dashboard_ro login password '<strong password>';
--   grant usage on schema public, extensions to dashboard_ro;
--   grant select on all tables in schema public to dashboard_ro;
-- Through the Supabase pooler the username is dashboard_ro.<project-ref>.
