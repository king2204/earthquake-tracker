"""Idempotent writes: alias resolution, merges, newer-wins upserts, revisions, raw rows."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta

import psycopg

from quake.models import Quake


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
    absorbed: frozenset[str]  # other stored canonical ids that are the same event and must merge into it
    known: bool  # True if any of quake.ids was already stored (or seen earlier in the batch)


def plan_canonical(quakes: Sequence[Quake], alias_map: Mapping[str, str]) -> list[Planned]:
    """Pure. Pick the canonical row for each quake.

    alias_map maps every stored alias_id -> event_id. For each quake, collect the canonical ids of all
    its known ids (including ones assigned earlier in this same batch). None known -> canonical =
    quake.id (a new event). One known -> that one. Several known -> the smallest event_id wins and the
    others are `absorbed`. Quakes are processed in order, so later quakes see earlier assignments.
    """
    raise NotImplementedError


def upsert_batch(
    conn: psycopg.Connection, quakes: Sequence[Quake], *, min_mag: float, keep_raw: bool
) -> UpsertResult:
    """Write one batch atomically (`with conn.transaction()`).

    1 read for alias_map, plan_canonical(), merge absorbed rows (repoint aliases, move revisions and
    alert_log rows, delete the absorbed earthquakes rows), 1 read for stored `updated`, then executemany:
    insert/update earthquakes only when incoming updated > stored updated (several versions of one
    event in a batch -> newest wins), upsert every id into event_aliases, insert one
    earthquake_revisions row per accepted version, and raw_events rows when keep_raw.
    Unknown events with mag < min_mag or mag null are skipped; known events are always applied, so a
    downgrade below min_mag or a deletion still lands.
    """
    raise NotImplementedError


def prune_raw(conn: psycopg.Connection, older_than: timedelta = timedelta(days=30)) -> int:
    """Delete raw_events fetched more than `older_than` ago; return how many were deleted."""
    raise NotImplementedError
