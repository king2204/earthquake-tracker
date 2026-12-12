from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest

from quake.models import Quake
from quake.parse import parse_feature, parse_features
from quake.store import Planned, UpsertResult, find_owners, plan_canonical, prune_raw, upsert_batch

T0 = datetime(2026, 11, 1, tzinfo=UTC)


def quake(
    event_id: str = "us7000aaaa", *, ids: tuple[str, ...] = (), minutes: int = 0, **fields: Any
) -> Quake:
    """A valid Quake updated `minutes` after T0; extra ids follow the preferred id."""
    values: dict[str, Any] = {
        "id": event_id,
        "ids": (event_id, *ids),
        "time": T0,
        "updated": T0 + timedelta(minutes=minutes),
        "mag": 4.5,
        "mag_type": "mb",
        "place": "100 km W of Somewhere",
        "status": "reviewed",
        "type": "earthquake",
        "tsunami": False,
        "sig": 312,
        "net": "us",
        "alert": None,
        "felt": None,
        "lon": 100.5,
        "lat": 15.0,
        "depth_km": 10.0,
        "url": None,
        "title": None,
    }
    return Quake(**(values | fields))


class Resolver:
    """Stands in for UsgsClient.resolve: answers from a dict, records calls, fails on any other id."""

    def __init__(self, answers: dict[str, str | None] | None = None) -> None:
        self.answers = answers or {}
        self.calls: list[str] = []

    def __call__(self, event_id: str) -> str | None:
        self.calls.append(event_id)
        if event_id not in self.answers:
            pytest.fail(f"unexpected USGS lookup of {event_id}")
        return self.answers[event_id]


def upsert(
    conn: psycopg.Connection, *quakes: Quake, keep_raw: bool = False, resolve: Resolver | None = None
) -> UpsertResult:
    return upsert_batch(conn, quakes, min_mag=2.5, keep_raw=keep_raw, resolve=resolve or Resolver())


def plan(
    *quakes: Quake,
    aliases: dict[str, str] | None = None,
    preferred: dict[str, str] | None = None,
    owners: dict[str, str | None] | None = None,
) -> list[Planned]:
    """plan_canonical where each stored row's preferred id defaults to its event_id."""
    aliases = aliases or {}
    preferred = {row: row for row in aliases.values()} | (preferred or {})
    return plan_canonical(quakes, aliases, preferred, owners or {})


def scalar(conn: psycopg.Connection, query: str, params: tuple = ()) -> Any:
    return conn.execute(query, params).fetchone()[0]


def revisions(conn: psycopg.Connection, event_id: str) -> list[tuple]:
    return conn.execute(
        "select updated, mag from earthquake_revisions where event_id = %s order by updated", (event_id,)
    ).fetchall()


def aliases(conn: psycopg.Connection) -> dict[str, str]:
    return dict(conn.execute("select alias_id, event_id from event_aliases").fetchall())


@pytest.fixture
def stale_pair(usgs_json) -> tuple[Quake, Quake]:
    """Two live USGS events; pr2023057002 still lists us6000jrmm, which USGS files under itself."""
    quakes = {q.id: q for q in parse_features(usgs_json("stale_association.json")["features"])[0]}
    return quakes["pr2023057002"], quakes["us6000jrmm"]


# --- plan_canonical and find_owners (pure) ---


def test_plan_new_event_is_its_own_row() -> None:
    [planned] = plan(quake("us1", ids=("at1",)))

    assert (planned.canonical, planned.absorbed, planned.known) == ("us1", frozenset(), False)


def test_plan_own_id_reaches_its_stored_row() -> None:
    [planned] = plan(quake("ak2"), aliases={"us1": "us1", "ak2": "us1"}, preferred={"us1": "ak2"})

    assert (planned.canonical, planned.absorbed, planned.known) == ("us1", frozenset(), True)


def test_plan_claims_a_row_usgs_files_under_the_quake() -> None:
    [planned] = plan(quake("ak2", ids=("us1",)), aliases={"us1": "us1"}, owners={"us1": "ak2"})

    assert (planned.canonical, planned.absorbed, planned.known) == ("us1", frozenset(), True)


@pytest.mark.parametrize("owner", ["us1", "nc9", None])
def test_plan_never_claims_a_row_usgs_files_elsewhere(owner: str | None) -> None:
    [planned] = plan(quake("pr2", ids=("us1",)), aliases={"us1": "us1"}, owners={"us1": owner})

    assert (planned.canonical, planned.absorbed, planned.known) == ("pr2", frozenset(), False)


def test_plan_asks_about_the_rows_current_preferred_id() -> None:
    stored = {"aliases": {"us1": "us1", "ak2": "us1"}, "preferred": {"us1": "ak2"}}

    [by_matched_alias] = plan(quake("nc3", ids=("us1",)), **stored, owners={"us1": "nc3"})
    [by_preferred_id] = plan(quake("nc3", ids=("us1",)), **stored, owners={"ak2": "nc3"})

    assert by_matched_alias.canonical == "nc3"
    assert by_preferred_id.canonical == "us1"


def test_plan_merges_confirmed_rows_into_the_smallest() -> None:
    [planned] = plan(
        quake("c1", ids=("b1", "a1", "d1")),
        aliases={"a1": "a1", "b1": "b1", "d1": "d1"},
        owners={"a1": "c1", "b1": "c1", "d1": "d1"},  # d1 is a live event of its own
    )

    assert (planned.canonical, planned.absorbed) == ("a1", frozenset({"b1"}))


@pytest.mark.parametrize("reverse", [False, True])
def test_plan_conflict_pair_in_one_batch_stays_apart(reverse: bool) -> None:
    pair = [quake("pr2023057002", ids=("us6000jrmm",)), quake("us6000jrmm")]

    plans = plan(*(reversed(pair) if reverse else pair))

    assert {p.quake.id: p.canonical for p in plans} == {
        "pr2023057002": "pr2023057002",
        "us6000jrmm": "us6000jrmm",
    }


def test_plan_later_version_reaches_the_same_row() -> None:
    first, second = plan(quake("x1"), quake("x1", minutes=5))

    assert (first.canonical, first.known) == ("x1", False)
    assert (second.canonical, second.known) == ("x1", True)


def test_plan_earlier_version_follows_a_later_merge() -> None:
    first, second = plan(
        quake("z9"),
        quake("z9", ids=("a1",), minutes=5),
        aliases={"a1": "a1", "z9": "z9"},
        owners={"a1": "z9"},
    )

    assert (first.canonical, first.absorbed) == ("a1", frozenset())
    assert (second.canonical, second.absorbed) == ("a1", frozenset({"z9"}))


def test_plan_stored_row_beats_a_row_new_in_this_batch() -> None:
    first, second = plan(
        quake("z9"), quake("z9", ids=("b1",), minutes=5), aliases={"b1": "b1"}, owners={"b1": "z9"}
    )

    assert first.canonical == second.canonical == "b1"
    assert second.absorbed == frozenset()  # z9 was never stored, so there is nothing to merge


def test_find_owners_lets_the_batch_answer_without_a_lookup() -> None:
    resolve = Resolver()
    batch = [quake("pr2023057002", ids=("us6000jrmm",)), quake("us6000jrmm")]

    owners = find_owners(batch, {"us6000jrmm": "us6000jrmm"}, {"us6000jrmm": "us6000jrmm"}, resolve)

    assert owners == {"us6000jrmm": "us6000jrmm"}
    assert resolve.calls == []


def test_find_owners_looks_each_id_up_once_and_only_for_stored_rows() -> None:
    resolve = Resolver({"us1": "ak2"})
    batch = [
        quake("ak2", ids=("us1", "at9")),
        quake("nc3", ids=("us1",)),
        quake("ak2", ids=("us1",), minutes=5),
    ]

    owners = find_owners(batch, {"us1": "us1"}, {"us1": "us1"}, resolve)

    assert owners == {"us1": "ak2"}
    assert resolve.calls == ["us1"]  # at9 is not stored, so nobody asks about it


# --- upsert_batch (PostGIS) ---


def test_insert_new_events(conn: psycopg.Connection, usgs_json) -> None:
    quakes, _ = parse_features(usgs_json("query_page.json")["features"])

    assert upsert(conn, *quakes) == UpsertResult(inserted=3)
    row = conn.execute(
        "select preferred_id, ids, mag, st_x(geom::geometry), st_y(geom::geometry), depth_km, time"
        " from earthquakes where event_id = 'us7000tv0f'"
    ).fetchone()
    assert row == (
        "us7000tv0f",
        ["us7000tv0f", "av94479133", "aka2026vpnonl"],
        Decimal("2.5"),
        -177.1957,
        51.4913,
        10.0,
        datetime(2026, 11, 1, 0, 27, 24, 589000, tzinfo=UTC),
    )
    # Only preferred ids become aliases; associated ids live in the ids column.
    assert aliases(conn) == {q.id: q.id for q in quakes}
    assert scalar(conn, "select count(*) from earthquake_revisions") == 3
    assert scalar(conn, "select count(*) from raw_events") == 0


def test_rerunning_an_identical_batch_changes_nothing(conn: psycopg.Connection, usgs_json) -> None:
    quakes, _ = parse_features(usgs_json("query_page.json")["features"])
    upsert(conn, *quakes)

    assert upsert(conn, *quakes) == UpsertResult(unchanged=3)
    assert scalar(conn, "select count(*) from earthquakes") == 3
    assert len(aliases(conn)) == 3
    assert scalar(conn, "select count(*) from earthquake_revisions") == 3


def test_newer_version_wins_and_older_is_ignored(conn: psycopg.Connection) -> None:
    upsert(conn, quake(minutes=10, mag=4.0))

    assert upsert(conn, quake(minutes=20, mag=4.6)) == UpsertResult(updated=1)
    assert upsert(conn, quake(minutes=5, mag=3.0)) == UpsertResult(unchanged=1)
    assert upsert(conn, quake(minutes=20, mag=9.9)) == UpsertResult(unchanged=1)  # equal is not newer
    assert scalar(conn, "select mag from earthquakes") == Decimal("4.6")
    assert revisions(conn, "us7000aaaa") == [
        (T0 + timedelta(minutes=10), Decimal("4.0")),
        (T0 + timedelta(minutes=20), Decimal("4.6")),
    ]


def test_update_keeps_first_seen_at_and_bumps_last_changed_at(conn: psycopg.Connection) -> None:
    upsert(conn, quake(minutes=10))
    conn.execute("update earthquakes set first_seen_at = '2020-01-01Z', last_changed_at = '2020-01-01Z'")

    upsert(conn, quake(minutes=20))

    first_seen, changed_now = conn.execute(
        "select first_seen_at, last_changed_at = now() from earthquakes"
    ).fetchone()
    assert first_seen == datetime(2020, 1, 1, tzinfo=UTC)
    assert changed_now is True


def test_same_event_twice_in_one_batch_keeps_the_newest(conn: psycopg.Connection) -> None:
    result = upsert(conn, quake(minutes=20, mag=5.1), quake(minutes=10, mag=4.0))

    assert result == UpsertResult(inserted=1, unchanged=1)
    assert scalar(conn, "select mag from earthquakes") == Decimal("5.1")
    assert revisions(conn, "us7000aaaa") == [(T0 + timedelta(minutes=20), Decimal("5.1"))]


def test_new_event_seen_twice_below_min_mag_is_skipped(conn: psycopg.Connection) -> None:
    assert upsert(conn, quake(minutes=10, mag=2.0), quake(minutes=20, mag=2.1)) == UpsertResult(skipped=2)
    assert scalar(conn, "select count(*) from earthquakes") == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_conflict_pair_in_one_batch_gives_two_rows(
    conn: psycopg.Connection, stale_pair: tuple[Quake, Quake], reverse: bool
) -> None:
    batch = reversed(stale_pair) if reverse else stale_pair

    assert upsert(conn, *batch) == UpsertResult(inserted=2)  # the default Resolver fails on any lookup
    assert conn.execute(
        "select event_id, preferred_id, mag from earthquakes order by event_id"
    ).fetchall() == [
        ("pr2023057002", "pr2023057002", Decimal("3.54")),
        ("us6000jrmm", "us6000jrmm", Decimal("3.2")),
    ]
    assert aliases(conn) == {"pr2023057002": "pr2023057002", "us6000jrmm": "us6000jrmm"}


def test_conflict_across_batches_asks_usgs_and_gives_two_rows(
    conn: psycopg.Connection, stale_pair: tuple[Quake, Quake]
) -> None:
    pr, jrmm = stale_pair
    upsert(conn, jrmm)
    resolve = Resolver({"us6000jrmm": "us6000jrmm"})  # USGS: us6000jrmm is its own live event

    assert upsert(conn, pr, resolve=resolve) == UpsertResult(inserted=1)
    assert resolve.calls == ["us6000jrmm"]
    assert scalar(conn, "select count(*) from earthquakes") == 2
    assert aliases(conn) == {"pr2023057002": "pr2023057002", "us6000jrmm": "us6000jrmm"}


def test_conflict_across_batches_in_the_other_order_needs_no_lookup(
    conn: psycopg.Connection, stale_pair: tuple[Quake, Quake]
) -> None:
    pr, jrmm = stale_pair
    upsert(conn, pr)

    assert upsert(conn, jrmm) == UpsertResult(inserted=1)  # us6000jrmm was never an alias of pr's row
    assert scalar(conn, "select count(*) from earthquakes") == 2


def test_preferred_id_change_updates_the_same_row(conn: psycopg.Connection) -> None:
    upsert(conn, quake("us7000u5s8", minutes=10))
    resolve = Resolver({"us7000u5s8": "aka2026ynkfsm"})

    result = upsert(conn, quake("aka2026ynkfsm", ids=("us7000u5s8",), minutes=20), resolve=resolve)

    assert result == UpsertResult(updated=1)
    assert conn.execute("select event_id, preferred_id, ids from earthquakes").fetchall() == [
        ("us7000u5s8", "aka2026ynkfsm", ["aka2026ynkfsm", "us7000u5s8"])
    ]
    assert aliases(conn) == {"us7000u5s8": "us7000u5s8", "aka2026ynkfsm": "us7000u5s8"}
    # The new preferred id is now an alias, so the next version needs no lookup.
    assert upsert(conn, quake("aka2026ynkfsm", ids=("us7000u5s8",), minutes=30)) == UpsertResult(updated=1)


def test_merge_of_two_stored_rows_when_usgs_says_so(conn: psycopg.Connection, insert_quake) -> None:
    insert_quake("us7000aaaa", updated=T0, mag=5.5)
    insert_quake("us7000bbbb", updated=T0, mag=5.7)
    conn.execute(
        "update earthquakes set ids = array['us7000bbbb', 'ak2026bbbb'] where event_id = 'us7000bbbb'"
    )
    conn.execute("update earthquakes set first_seen_at = '2020-01-01Z' where event_id = 'us7000bbbb'")
    conn.execute("insert into event_aliases values ('ak2026bbbb', 'us7000bbbb')")  # an earlier preferred id
    conn.execute(
        """
        insert into earthquake_revisions (event_id, updated, mag, status) values
            ('us7000aaaa', %(t0)s, 5.5, 'reviewed'),
            ('us7000bbbb', %(t0)s, 5.7, 'reviewed'),
            ('us7000bbbb', %(t0)s - interval '1 hour', 5.0, 'automatic')
        """,
        {"t0": T0},
    )
    conn.execute(
        """
        insert into alert_log (event_id, channel, mag) values
            ('us7000aaaa', 'discord', 5.5), ('us7000bbbb', 'discord', 5.7), ('us7000bbbb', 'line', 5.7)
        """
    )
    resolve = Resolver({"us7000bbbb": "us7000aaaa"})  # USGS: us7000bbbb now belongs to us7000aaaa

    result = upsert(
        conn, quake("us7000aaaa", ids=("us7000bbbb", "usauto7000aaaa"), minutes=60, mag=6.0), resolve=resolve
    )

    assert result == UpsertResult(updated=1, merged=1)
    assert conn.execute("select event_id, mag from earthquakes").fetchall() == [
        ("us7000aaaa", Decimal("6.0"))
    ]
    assert set(scalar(conn, "select ids from earthquakes")) == {
        "us7000aaaa",
        "us7000bbbb",
        "ak2026bbbb",
        "usauto7000aaaa",
    }
    assert scalar(conn, "select first_seen_at from earthquakes") == datetime(2020, 1, 1, tzinfo=UTC)
    assert aliases(conn) == {  # usauto7000aaaa was never a preferred id, so it is no alias
        "us7000aaaa": "us7000aaaa",
        "us7000bbbb": "us7000aaaa",
        "ak2026bbbb": "us7000aaaa",
    }
    assert revisions(conn, "us7000aaaa") == [
        (T0 - timedelta(hours=1), Decimal("5.0")),  # moved from the absorbed row
        (T0, Decimal("5.5")),  # both rows had this `updated`; the survivor's copy stays
        (T0 + timedelta(hours=1), Decimal("6.0")),  # the version just accepted
    ]
    assert conn.execute("select event_id, channel, mag from alert_log order by channel").fetchall() == [
        ("us7000aaaa", "discord", Decimal("5.5")),
        ("us7000aaaa", "line", Decimal("5.7")),
    ]


def test_update_keeps_every_associated_id_in_the_ids_column(conn: psycopg.Connection) -> None:
    upsert(conn, quake("us7000aaaa", ids=("at00aaaa",), minutes=10))

    upsert(conn, quake("us7000aaaa", minutes=20))  # USGS no longer lists at00aaaa

    assert scalar(conn, "select ids from earthquakes") == ["us7000aaaa", "at00aaaa"]


def test_deleted_event_is_soft_deleted(conn: psycopg.Connection, insert_quake, usgs_json) -> None:
    deleted = parse_feature(usgs_json("deleted_event.json")["features"][0])
    insert_quake("nn00927680", updated=deleted.updated - timedelta(hours=1), mag=2.7)

    assert upsert(conn, deleted) == UpsertResult(updated=1)
    assert conn.execute("select status, mag from earthquakes").fetchone() == ("deleted", Decimal("1.59"))


def test_known_event_downgraded_below_min_mag_is_applied(conn: psycopg.Connection) -> None:
    upsert(conn, quake(minutes=10, mag=2.7))

    assert upsert(conn, quake(minutes=20, mag=2.3)) == UpsertResult(updated=1)
    assert scalar(conn, "select mag from earthquakes") == Decimal("2.3")


def test_unknown_low_and_null_magnitude_events_are_skipped(conn: psycopg.Connection) -> None:
    result = upsert(conn, quake("us7000low1", mag=2.4), quake("us7000null", mag=None))

    assert result == UpsertResult(skipped=2)
    for table in ("earthquakes", "event_aliases", "earthquake_revisions"):
        assert scalar(conn, f"select count(*) from {table}") == 0


def test_raw_rows_written_only_when_keep_raw(conn: psycopg.Connection, usgs_json) -> None:
    features = usgs_json("query_page.json")["features"]
    upsert(conn, parse_feature(features[0]))
    assert scalar(conn, "select count(*) from raw_events") == 0

    quakes, _ = parse_features(features, keep_raw=True)
    upsert(conn, *quakes, keep_raw=True)

    assert conn.execute("select payload from raw_events order by event_id").fetchall() == [
        (features[1],),
        (features[0],),
        (features[2],),
    ]


def test_a_batch_reads_twice_and_never_per_row(conn: psycopg.Connection, monkeypatch, insert_quake) -> None:
    insert_quake("us7000bbbb", updated=T0)
    statements: list[str] = []
    real_execute = psycopg.Cursor.execute

    def spy(self, query, *args, **kwargs):
        statements.append(str(query))
        return real_execute(self, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.Cursor, "execute", spy)
    batch = [quake(f"us70000{n:03d}", minutes=n) for n in range(50)]
    resolve = Resolver({"us7000bbbb": "us7000bbbb"})
    upsert(conn, *batch, quake("us7000aaaa", ids=("us7000bbbb",), minutes=60), resolve=resolve)

    assert len([s for s in statements if s.lstrip().lower().startswith("select")]) == 2


def test_prune_raw_deletes_only_rows_older_than_30_days(conn: psycopg.Connection) -> None:
    conn.execute(
        """
        insert into raw_events (event_id, updated, payload, fetched_at) values
            ('old', %(t0)s, '{}', now() - interval '31 days'),
            ('recent', %(t0)s, '{}', now() - interval '29 days')
        """,
        {"t0": T0},
    )

    assert prune_raw(conn) == 1
    assert conn.execute("select event_id from raw_events").fetchall() == [("recent",)]
