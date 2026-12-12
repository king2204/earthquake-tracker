-- Supabase serves the public schema through its REST API to the anon and authenticated roles.
-- Row level security without policies shuts that door. The table owner (who runs the pipeline) bypasses
-- RLS; the read-only dashboard role gets select policies when it is created (README, Deploy).
alter table earthquakes enable row level security;
alter table event_aliases enable row level security;
alter table earthquake_revisions enable row level security;
alter table raw_events enable row level security;
alter table ingest_runs enable row level security;
alter table alert_log enable row level security;
alter table schema_migrations enable row level security;
