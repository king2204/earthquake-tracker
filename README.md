# Earthquake Tracker

[![CI](https://github.com/king2204/earthquake-tracker/actions/workflows/ci.yml/badge.svg)](https://github.com/king2204/earthquake-tracker/actions/workflows/ci.yml)

Every hour, USGS earthquakes flow into Postgres/PostGIS; big ones near Thailand trigger Discord and LINE
alerts, and a public Streamlit dashboard shows the rest.

**Live dashboard: https://earthquake-tracker-th.streamlit.app**

![Dashboard: headline numbers, world map, earthquakes near Thailand, magnitude distribution, pipeline health](docs/demo.gif)

## What it does

- **Ingests** earthquakes of magnitude 2.5 and above worldwide from the USGS FDSN event service every hour,
  including later revisions and deletions, not just new events.
- **Backfills** five years of history (2021-12 to 2026-12), one resumable month at a time.
- **Alerts** on Discord and LINE for M5.0+ earthquakes within 1,500 km of Bangkok, once per event and channel.
- **Shows** a Streamlit dashboard: headline numbers, a world map, earthquakes near Thailand, the magnitude
  distribution and pipeline health, all in Thai time (UTC+7).
- **Runs unattended** on GitHub Actions and Supabase free tiers, recording every run in the database.

## Architecture

```
GitHub Actions (hourly, minute 17) ─> quake ingest ─> USGS FDSN /query (updatedafter watermark, paged)
                                          │
                                          ▼
                      Postgres + PostGIS (local Docker → Supabase session pooler)
                      earthquakes · event_aliases · earthquake_revisions · raw_events · ingest_runs · alert_log
                                          │
            quake alert ──────────────────┼─> Discord webhook + LINE push (M≥5, ≤1,500 km of Bangkok, once per event/channel)
            Streamlit dashboard ──────────┘   (cached aggregate queries; map, near-Thailand, magnitude bins, pipeline health)
```

## Key decisions

1. **Incremental by update time, not the summary feeds.** Why: feeds filter by origin time and miss revisions
   and deletions, and `updatedafter` needs an explicit `starttime` (the default dropped 9 of 38 updates in a live test).
2. **The watermark is the newest `updated` fetched, not stored.** Why: it advances even when every fetched event
   is filtered out.
3. **Scope: M ≥ 2.5 worldwide.** Why: the 5-year backfill (139,380 events) takes 136 MB including PostGIS,
   well inside the 500 MB free database; all magnitudes (≈ 140k a year) would not fit.
4. **USGS decides identity.** A row keeps the first preferred id it was stored under; a feature takes over a
   stored row through a shared id only when the USGS `eventid` lookup says that row's id now belongs to it.
   Why: preferred ids change (`us7000u5s8` now resolves to `aka2026ynkfsm`), but USGS also serves separate,
   live events that list each other's ids. Merging on any shared id lost 3 real events in the backfill, which
   the month-by-month check against `/count` caught.
5. **Newer wins.** Why: writing only a newer `updated` makes overlapping windows and re-runs harmless.
6. **Soft deletes.** Why: a deleted event stays as `status = 'deleted'` and drops out of alerts and analytics.
7. **Raw GeoJSON for incremental runs only, kept 30 days.** Why: backfilled history can always be fetched from
   USGS again.
8. **Batch writes.** Why: two reads and one `executemany` transaction per batch, with alias and change logic in
   pure, unit-tested functions.
9. **Alerts only for quakes from the last 24 hours, once per event and channel.** Why: a backfill can never
   alert, and LINE retry keys (deduped for 24 h) plus `alert_log` stop repeats.
10. **Alert radius 1,500 km, not 1,000.** Why: the 2025-03-28 M7.7 that shook Bangkok struck 1,034 km away.
    Over the last 5 years 1,000 km gives 61 M5+ alerts and no M6+ at all; 1,500 km gives 161 (about 3 a
    month) including 10 M6+. Change it with `ALERT_RADIUS_KM`. The dashboard's Near Thailand panel and
    insight 3 keep the 1,000 km of the project brief, so a quake 1,000–1,500 km away can alert without
    showing there.
11. **Supabase through the session pooler, PostGIS in schema `extensions`.** Why: the direct host is IPv6-only
    and GitHub runners are IPv4-only. Every table has row level security, so Supabase's public REST API
    cannot touch the data.
12. **Free-tier guardrails.** Why: cached dashboard queries (pooler egress counts toward 5 GB), 300 free LINE
    pushes a month, cron at minute 17 because top-of-hour runs start late, and no keep-alive hack for GitHub's
    60-day rule (see Runbook).

## Tables

| Table | Holds |
|---|---|
| `earthquakes` | One row per real-world event under its canonical id: PostGIS point, magnitude, depth, status, type, USGS `updated` time. |
| `event_aliases` | Every USGS preferred id an event has had, pointing at its row. |
| `earthquake_revisions` | One row per accepted version of an event (magnitude, depth, status, place). |
| `raw_events` | Raw GeoJSON from incremental runs, pruned after 30 days. |
| `ingest_runs` | One row per run: mode, window, status, counts, the watermark (`max_updated_seen`) and any error. |
| `alert_log` | Alerts sent, at most one per event and channel. |
| `schema_migrations` | Migration files already applied. |

## Quickstart

Needs Docker and [uv](https://docs.astral.sh/uv/).

```bash
docker compose up -d                  # PostGIS on 127.0.0.1:54329
uv sync
cp .env.example .env
uv run quake migrate
uv run quake backfill --start 2021-12-01 --end 2026-12-13   # resumable: re-run to continue
uv run quake ingest
uv run quake alert --dry-run
uv run --env-file .env streamlit run dashboard/app.py
```

The `quake` commands read `.env` themselves; the dashboard takes `DATABASE_URL` from the environment (hence
`--env-file`) or from `.streamlit/secrets.toml`.

## Running tests

Integration tests need a disposable PostGIS database whose name contains `test`; its `public` schema is
rebuilt at the start of every session.

```bash
docker compose exec db createdb -U quake quake_test
export TEST_DATABASE_URL=postgresql://quake:quake@127.0.0.1:54329/quake_test
uv run pytest --cov=quake --cov-report=term-missing
uv run ruff check . && uv run ruff format --check .
```

Without `TEST_DATABASE_URL` the database tests are skipped locally and fail in CI.

## Deploy

1. **Supabase.** Create a free project and copy its **Session pooler** connection string (port 5432).
   `quake migrate` installs PostGIS into schema `extensions`, where Supabase expects extensions.
2. **GitHub secrets.** `cp .env.deploy.example .env.deploy`, fill in the Supabase pooler URL and the
   Discord/LINE credentials, then `gh secret set -f .env.deploy`. `.env.deploy` is gitignored.
3. **Load history.** Run the Backfill workflow (`gh workflow run backfill.yml -f start=2021-12-01
   -f end=2026-12-13`) or run `quake backfill` locally with `DATABASE_URL` pointing at the pooler. The
   Ingest workflow then runs every hour; `gh workflow run ingest.yml` starts one now.
4. **Read-only role.** In the Supabase SQL editor, with your own password:

   ```sql
   create role dashboard_ro login password '<strong password>';
   grant usage on schema public, extensions to dashboard_ro;
   grant select on earthquakes, ingest_runs to dashboard_ro;
   create policy dashboard_read on earthquakes for select to dashboard_ro using (true);
   create policy dashboard_read on ingest_runs for select to dashboard_ro using (true);
   ```

   Every table has row level security (migration 002), so the project's REST API (the `anon` key) can
   neither read nor write them; the dashboard reads only these two tables. Through the pooler its username
   is `dashboard_ro.<project-ref>`.
5. **Streamlit Community Cloud.** New app → this repository, entrypoint `dashboard/app.py` (Cloud installs
   `dashboard/requirements.txt`). Under Advanced settings choose Python 3.12 and add the secret
   `DATABASE_URL = "postgresql://dashboard_ro.<project-ref>:<password>@<pooler-host>:5432/postgres"`.

## Runbook

- **Hourly runs stopped.** GitHub disables scheduled workflows in public repositories after 60 days without
  repository activity, and emails whoever last edited the cron. Re-enable with `gh workflow enable ingest.yml`.
- **Database unreachable.** Supabase pauses inactive free projects. Restore the project in the Supabase
  dashboard; the next run picks up from its watermark.
- **A run failed.** Failed runs are recorded in `ingest_runs` with their error and listed under Pipeline
  health on the dashboard; the Actions log has the full traceback. Writes are idempotent, so re-running
  (`gh workflow run ingest.yml`) is safe.
- **Catching up after a long outage.** The first run after weeks offline reads every update since its
  watermark, at every magnitude. If that outgrows the 20-minute job timeout, run `uv run quake ingest` once
  from your machine with `DATABASE_URL` set to the pooler URL; there is no timeout there.
- **One backfill at a time.** Ingest and Backfill share a concurrency group so they never write at once,
  and GitHub keeps only one pending run per group: a second queued backfill can be replaced by the next
  hourly ingest. Start another backfill only after the running one finishes.

## Verified

- **Backfill against the source.** Monthly counts in the database equal USGS `/count` for the same windows in
  61 of 61 months (139,380 events, 2021-12-01 to 2026-12-12). The first run of this check found 3 missing
  events, which led to decision 4.
- **Idempotent ingest.** A second hourly run right after the first fetches only the 15-minute overlap and
  changes nothing.
- **Tests.** 175 tests (unit, PostGIS integration, Streamlit AppTest) cover 99% of `src/quake`; CI runs them
  against a PostGIS service container.

## Insights

<!-- insights:start -->
Generated by `uv run quake insights` from the 5-year backfill plus the first hourly runs (2021-12-01 to 2026-12-12, 138,267 M2.5+ earthquakes). The SQL is in `sql/insights/`.

### 1. Alaska holds almost a quarter of the M2.5+ catalog

32,515 of the 138,267 M2.5+ earthquakes (23.5%) are in Alaska, more than Indonesia, Russia and Japan combined (19,467). That measures Alaska's dense seismic network more than its seismicity: small quakes are only catalogued where local networks report them (CA is California).

<details><summary>Table</summary>

| region | events | share_pct |
| --- | --- | --- |
| Alaska | 32515 | 23.5 |
| Indonesia | 8429 | 6.1 |
| Russia | 6302 | 4.6 |
| Puerto Rico | 5694 | 4.1 |
| CA | 5012 | 3.6 |
| Philippines | 4869 | 3.5 |
| Japan | 4736 | 3.4 |
| Papua New Guinea | 3411 | 2.5 |
| Hawaii | 3074 | 2.2 |
| Tonga | 2870 | 2.1 |
| Chile | 2847 | 2.1 |
| Vanuatu | 2185 | 1.6 |
| South Sandwich Islands region | 1857 | 1.3 |
| south of the Fiji Islands | 1837 | 1.3 |
| Texas | 1793 | 1.3 |

</details>

### 2. A third of re-published events changed magnitude (early numbers)

In the first incremental runs, 7 of 21 events with two or more stored versions changed magnitude, by 0.24 on average. The sample is tiny: this insight needs at least a week of hourly history.

<details><summary>Table</summary>

| status | events | mag_changed | changed_pct | avg_abs_change |
| --- | --- | --- | --- | --- |
| automatic | 2 | 0 | 0.0 | 0.00 |
| reviewed | 19 | 7 | 36.8 | 0.24 |
| all | 21 | 7 | 33.3 | 0.24 |

</details>

### 3. Within 1,000 km of Bangkok: 83 to 180 M2.5+ quakes a year, none above M5.9

Full years range from 83 (2024) to 180 (2022), and the largest were M5.9 near Kengtung, Myanmar (2022) and in the Andaman Sea (2023). The 2025 M7.7 is missing because its epicentre was 1,034 km away, which is why alerts use 1,500 km. The `?` in some place names comes from USGS.

<details><summary>Table</summary>

| year | events | max_mag | largest_place |
| --- | --- | --- | --- |
| 2021 | 16 | 5.7 | 88 km NNW of Phôngsali, Laos |
| 2022 | 180 | 5.9 | 53 km S of K?ng Tung, Myanmar |
| 2023 | 155 | 5.9 | 152 km SE of Port Blair, India |
| 2024 | 83 | 5.1 | 53 km NNE of Kon Tum, Vietnam |
| 2025 | 160 | 5.4 | 276 km SSE of Port Blair, India |
| 2026 | 53 | 5.2 | 41 km SSE of Syriam, Burma (Myanmar) |

</details>

### 4. Gutenberg–Richter: b ≈ 1.21 above Mc 4.4

Counts jump from 7,160 at M3.5–4.0 to 42,770 at M4.0–4.5: below about M4.5 only regions with dense networks report quakes, so the catalog is complete from Mc 4.4 (maximum curvature). Above it, 50,420 events give b ≈ 1.21, a little above the usual global value near 1.0; mixing magnitude types (mb, Mww, ML) is a likely reason.

<details><summary>Table</summary>

| magnitude | events | n_at_least_m |
| --- | --- | --- |
| 2.5–3.0 | 33990 | 138267 |
| 3.0–3.5 | 15717 | 104277 |
| 3.5–4.0 | 7160 | 88560 |
| 4.0–4.5 | 42770 | 81400 |
| 4.5–5.0 | 29378 | 38630 |
| 5.0–5.5 | 6927 | 9252 |
| 5.5–6.0 | 1656 | 2325 |
| 6.0–6.5 | 453 | 669 |
| 6.5–7.0 | 144 | 216 |
| 7.0–7.5 | 51 | 72 |
| 7.5–8.0 | 20 | 21 |
| 8.5–9.0 | 1 | 1 |
| b = 1.21 (Mc = 4.4, 50420 events with M ≥ Mc) |  |  |

</details>

### 5. The 2025 Myanmar M7.7 aftershocks decayed fast

72 M2.5+ aftershocks within 300 km in the 90 days after the mainshock: 38 in the first week, 9 in the second, then 1 to 6 a week, the Omori-type decay you expect. USGS's global catalog sees mostly the larger aftershocks there; local networks recorded many more.

<details><summary>Table</summary>

| week | days_after | aftershocks |
| --- | --- | --- |
| 1 | 0–7 | 38 |
| 2 | 7–14 | 9 |
| 3 | 14–21 | 6 |
| 4 | 21–28 | 1 |
| 5 | 28–35 | 2 |
| 6 | 35–42 | 1 |
| 7 | 42–49 | 1 |
| 8 | 49–56 | 2 |
| 9 | 56–63 | 6 |
| 10 | 63–70 | 1 |
| 11 | 70–77 | 3 |
| 12 | 77–84 | 1 |
| 13 | 84–90 | 1 |

</details>
<!-- insights:end -->

## Limitations

- Catalog completeness is uneven by region: M2.5 is far more complete for US networks than elsewhere, so
  counts compare poorly across regions.
- The magnitude-revision insight needs at least 7 days of hourly history.

## License

[MIT](LICENSE)
