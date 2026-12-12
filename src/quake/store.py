"""Idempotent writes: alias resolution, merges, newer-wins upserts, revisions, raw rows."""

import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from quake.models import Quake

log = logging.getLogger(__name__)

SELECT_ALIASES = """
select a.alias_id, a.event_id, e.preferred_id
from event_aliases a join earthquakes e on e.event_id = a.event_id
where a.alias_id = any(%s)
"""
SELECT_STORED = "select event_id, updated, ids from earthquakes where event_id = any(%s)"

# Fold an absorbed row into the surviving one. Children move before the delete because the FKs cascade;
# both rows may hold a revision with the same `updated` or an alert on the same channel, so copies skip
# conflicts and the survivor's row wins.
MERGE_STATEMENTS = (
    """
    update earthquakes w
    set ids = w.ids || array(select unnest(a.ids) except select unnest(w.ids)),
        first_seen_at = least(w.first_seen_at, a.first_seen_at)
    from earthquakes a
    where w.event_id = %(winner)s and a.event_id = %(loser)s
    """,
    "update event_aliases set event_id = %(winner)s where event_id = %(loser)s",
    """
    insert into earthquake_revisions (event_id, updated, mag, mag_type, status, depth_km, place, recorded_at)
    select %(winner)s, updated, mag, mag_type, status, depth_km, place, recorded_at
    from earthquake_revisions where event_id = %(loser)s
    on conflict do nothing
    """,
    """
    insert into alert_log (event_id, channel, mag, sent_at)
    select %(winner)s, channel, mag, sent_at from alert_log where event_id = %(loser)s
    on conflict do nothing
    """,
    "delete from earthquakes where event_id = %(loser)s",
)

# The where clause keeps newer-wins true even if another writer got there between our read and write.
UPSERT_EARTHQUAKE = """
insert into earthquakes (event_id, preferred_id, ids, time, updated, mag, mag_type, place, status, type,
    tsunami, sig, net, alert, felt, depth_km, geom, url, title)
values (%(event_id)s, %(preferred_id)s, %(ids)s, %(time)s, %(updated)s, %(mag)s, %(mag_type)s, %(place)s,
    %(status)s, %(type)s, %(tsunami)s, %(sig)s, %(net)s, %(alert)s, %(felt)s, %(depth_km)s,
    st_setsrid(st_makepoint(%(lon)s, %(lat)s), 4326)::geography, %(url)s, %(title)s)
on conflict (event_id) do update set
    preferred_id = excluded.preferred_id, ids = excluded.ids, time = excluded.time,
    updated = excluded.updated, mag = excluded.mag, mag_type = excluded.mag_type, place = excluded.place,
    status = excluded.status, type = excluded.type, tsunami = excluded.tsunami, sig = excluded.sig,
    net = excluded.net, alert = excluded.alert, felt = excluded.felt, depth_km = excluded.depth_km,
    geom = excluded.geom, url = excluded.url, title = excluded.title, last_changed_at = now()
where earthquakes.updated < excluded.updated
"""
INSERT_ALIAS = "insert into event_aliases (alias_id, event_id) values (%s, %s) on conflict do nothing"
INSERT_REVISION = """
insert into earthquake_revisions (event_id, updated, mag, mag_type, status, depth_km, place)
values (%s, %s, %s, %s, %s, %s, %s)
on conflict do nothing
"""
INSERT_RAW = "insert into raw_events (event_id, updated, payload) values (%s, %s, %s) on conflict do nothing"


@dataclass(frozen=True)
class UpsertResult:
    inserted: int = 0  # new canonical rows
    updated: int = 0  # stored rows replaced by a newer version
    unchanged: int = 0  # stored copy already as new or newer
    skipped: int = 0  # new events below min_mag (or with no magnitude)
    merged: int = 0  # stored rows folded into another canonical row

    def __add__(self, other: "UpsertResult") -> "UpsertResult":
        return UpsertResult(
            self.inserted + other.inserted,
            self.updated + other.updated,
            self.unchanged + other.unchanged,
            self.skipped + other.skipped,
            self.merged + other.merged,
        )


@dataclass(frozen=True)
class Planned:
    quake: Quake
    canonical: str  # earthquakes.event_id this version is written to
    absorbed: frozenset[str]  # other stored rows that are the same event and must merge into it


def find_owners(
    quakes: Sequence[Quake],
    alias_map: Mapping[str, str],
    preferred: Mapping[str, str],
    resolve: Callable[[str], str | None],
) -> dict[str, str | None]:
    """Who USGS says owns each stored row a quake could claim: preferred id -> owner (None: deleted
    or unknown). A preferred id that is itself a feature id in this batch is live and owns itself;
    only the others are passed to `resolve`, once each."""
    feature_ids = {quake.id for quake in quakes}
    owners: dict[str, str | None] = {}
    for quake in quakes:
        for row in _claimable_rows(quake, alias_map):
            preferred_id = preferred[row]
            if preferred_id in owners:
                continue
            if preferred_id in feature_ids:
                owners[preferred_id] = preferred_id
            else:
                owners[preferred_id] = resolve(preferred_id)
                log.info(
                    "%s lists stored row %s; USGS files %s under %s",
                    quake.id,
                    row,
                    preferred_id,
                    owners[preferred_id],
                )
    return owners


def plan_canonical(
    quakes: Sequence[Quake],
    alias_map: Mapping[str, str],
    preferred: Mapping[str, str],
    owners: Mapping[str, str | None],
) -> list[Planned]:
    """Pure. Pick the canonical row for each quake; USGS decides identity.

    alias_map maps every stored alias (a USGS preferred id that row has had) -> event_id; preferred
    maps those rows' event_id -> current preferred_id; owners comes from find_owners(). A quake reaches
    a row through its own id (an alias, or an earlier quake in this batch with the same id). It claims a
    stored row through one of its other ids only if owners[that row's preferred_id] == quake.id, so a
    stale association never joins two live events. None reached -> canonical = quake.id (a new event).
    Otherwise the smallest stored event_id wins (the batch row if none is stored) and the other stored
    rows are `absorbed`, so merges only ever move rows that exist. Quakes are processed in order;
    `canonical` is where a quake ends up after any later merge.
    """
    stored = set(alias_map.values())
    assigned: dict[str, str] = {}  # quake id -> the row an earlier version in this batch went to
    merged_into: dict[str, str] = {}

    def follow(event_id: str) -> str:
        while event_id in merged_into:
            event_id = merged_into[event_id]
        return event_id

    steps = []
    for quake in quakes:
        own = assigned.get(quake.id, alias_map.get(quake.id))
        claimed = {row for row in _claimable_rows(quake, alias_map) if owners.get(preferred[row]) == quake.id}
        reached = {follow(row) for row in claimed | ({own} if own else set())}
        reached_stored = reached & stored
        canonical = min(reached_stored or reached or {quake.id})
        for other in reached - {canonical}:
            merged_into[other] = canonical
        assigned[quake.id] = canonical
        steps.append((quake, canonical, frozenset(reached_stored - {canonical})))
    # A later quake can fold an earlier quake's row into another one: write where it ended up.
    return [Planned(quake, follow(canonical), absorbed) for quake, canonical, absorbed in steps]


def _claimable_rows(quake: Quake, alias_map: Mapping[str, str]) -> Iterator[str]:
    """Stored rows a quake lists under its other ids; USGS must confirm before it may claim one."""
    return (alias_map[i] for i in quake.ids if i != quake.id and i in alias_map)


def upsert_batch(
    conn: psycopg.Connection,
    quakes: Sequence[Quake],
    *,
    min_mag: float,
    keep_raw: bool,
    resolve: Callable[[str], str | None],
) -> UpsertResult:
    """Write one batch in one transaction.

    First, outside the transaction so no transaction waits on the network: 1 read for aliases (with
    each row's preferred_id), find_owners() (calls `resolve`, normally UsgsClient.resolve, only for
    rows a quake lists under another id that the batch cannot answer) and plan_canonical(). This
    assumes one writer at a time (the workflows share a concurrency group). Then, in the transaction:
    merge absorbed rows (repoint aliases, move revisions and alert_log rows, delete the absorbed
    earthquakes rows), 1 read for stored `updated`, then executemany: insert/update earthquakes only
    when incoming updated > stored updated (several versions of one event in a batch -> newest wins),
    add each kept quake's own (preferred) id to event_aliases (associated ids live only in the `ids`
    column), insert one earthquake_revisions row per row written (its newest version in the batch),
    and (when keep_raw) raw_events rows for every feature that was not skipped. Events with no stored
    row are skipped when mag < min_mag or mag is null; stored events are always applied, so a
    downgrade below min_mag or a deletion still lands.
    """
    if not quakes:
        return UpsertResult()
    all_ids = list({i for quake in quakes for i in quake.ids})
    found = conn.execute(SELECT_ALIASES, (all_ids,)).fetchall()
    alias_map = {alias_id: event_id for alias_id, event_id, _ in found}
    preferred = {event_id: preferred_id for _, event_id, preferred_id in found}
    owners = find_owners(quakes, alias_map, preferred, resolve)
    plans = plan_canonical(quakes, alias_map, preferred, owners)

    with conn.transaction():
        merges = [{"loser": loser, "winner": p.canonical} for p in plans for loser in sorted(p.absorbed)]
        cur = conn.cursor()
        if merges:
            log.info("merging %s", ", ".join(f"{m['loser']} into {m['winner']}" for m in merges))
            for statement in MERGE_STATEMENTS:
                cur.executemany(statement, merges)

        versions: dict[str, list[Quake]] = {}  # canonical -> every version of that event in the batch
        for p in plans:
            versions.setdefault(p.canonical, []).append(p.quake)
        stored = {
            event_id: (updated, ids)
            for event_id, updated, ids in conn.execute(SELECT_STORED, (list(versions),)).fetchall()
        }

        counts = {"inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0}
        rows: list[dict[str, Any]] = []
        aliases: list[tuple[str, str]] = []
        revisions: list[tuple[Any, ...]] = []
        raws: list[tuple[Any, ...]] = []
        for canonical, batch_versions in versions.items():
            newest = max(batch_versions, key=lambda q: q.updated)
            old = stored.get(canonical)  # (updated, ids) of the stored row; None for a new event
            # Decided on the stored row: a new event seen twice in one batch is still new.
            if old is None and (newest.mag is None or newest.mag < min_mag):
                counts["skipped"] += len(batch_versions)
                continue
            aliases += [(alias, canonical) for alias in dict.fromkeys(q.id for q in batch_versions)]
            incoming_ids = dict.fromkeys(i for q in [newest, *batch_versions] for i in q.ids)
            if keep_raw:
                raws += [(q.id, q.updated, Jsonb(q.raw)) for q in batch_versions]
            if old is not None and newest.updated <= old[0]:
                counts["unchanged"] += len(batch_versions)
                continue
            ids = list(dict.fromkeys([*incoming_ids, *(old[1] if old else [])]))
            rows.append(
                {
                    **newest.model_dump(exclude={"id", "ids", "raw"}),
                    "event_id": canonical,
                    "preferred_id": newest.id,
                    "ids": ids,
                }
            )
            revisions.append(
                (
                    canonical,
                    newest.updated,
                    newest.mag,
                    newest.mag_type,
                    newest.status,
                    newest.depth_km,
                    newest.place,
                )
            )
            counts["inserted" if old is None else "updated"] += 1
            counts["unchanged"] += len(batch_versions) - 1  # older copies in this batch lose to `newest`

        cur.executemany(UPSERT_EARTHQUAKE, rows)
        cur.executemany(INSERT_ALIAS, aliases)
        cur.executemany(INSERT_REVISION, revisions)
        cur.executemany(INSERT_RAW, raws)
    return UpsertResult(**counts, merged=len(merges))


def prune_raw(conn: psycopg.Connection, older_than: timedelta = timedelta(days=30)) -> int:
    """Delete raw_events fetched more than `older_than` ago; return how many were deleted."""
    return conn.execute("delete from raw_events where fetched_at < now() - %s", (older_than,)).rowcount
