"""[R1] The rankings_meta SQL, EXECUTED against a real Postgres.

test_rankings_meta.py fakes the repositories; here the real statements run:
insert, delete of the day's snapshot, the "last snapshot on or before" read and
the "sin cambios" comparison over what the database gives back (types and
NULLs included). Also the missing-table path (migration 040 not applied).

rankings_meta is a session-local TEMP TABLE built from migration 040 itself
(without the foreign key: a temp table cannot reference a permanent one), so
nothing outside this connection is touched. A TEMP `rankings` shadows the real
one for latest_rankings_snapshot.

On purpose it reads only TEST_DATABASE_URL, never DATABASE_URL: an exported
production URL can never wake it up.
"""

from __future__ import annotations

import os
import pathlib
import re
from datetime import date

import pytest

psycopg2 = pytest.importorskip("psycopg2")

from src.scrapers import rankings  # noqa: E402
from src.scrapers.repositories.rankings import (  # noqa: E402
    RankingRecord,
    insert_ranking,
    latest_rankings_snapshot,
)
from src.scrapers.repositories.rankings_meta import (  # noqa: E402
    MetaTableMissing,
    delete_rankings_meta_for_snapshot,
    insert_ranking_meta,
    latest_rankings_meta_snapshot,
)

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="needs TEST_DATABASE_URL (real Postgres integration test)"
)

MIGRATION = pathlib.Path(__file__).resolve().parents[1] / "db" / "migrations" / "040_rankings_meta.sql"
DIC_8 = date(2026, 12, 8)
DIC_12 = date(2026, 12, 12)
DIC_15 = date(2026, 12, 15)
UPDATED = "Last updated: Saturday, Dec. 12"


def _temp_ddl() -> str:
    sql = MIGRATION.read_text(encoding="utf-8")
    match = re.search(r"CREATE TABLE IF NOT EXISTS rankings_meta \((.*?)\n\);", sql, re.S)
    assert match, "rankings_meta CREATE TABLE not found in migration 040"
    body = re.sub(r"\s+REFERENCES fighters\(id\) ON DELETE SET NULL", "", match.group(1))
    return "CREATE TEMP TABLE rankings_meta (" + body + "\n)"


@pytest.fixture
def conn():
    connection = psycopg2.connect(TEST_DATABASE_URL)
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


def _with_meta_table(connection):
    with connection.cursor() as cursor:
        cursor.execute(_temp_ddl())
    _assert_session_temp(connection, "rankings_meta")


def _assert_session_temp(connection, table: str) -> None:
    """`table`, as the code under test resolves it, is THIS session's temp table.

    Not by the text of to_regclass(): a temp table visible in the search path
    prints without its pg_temp_N prefix. pg_class says it directly."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.relpersistence, c.relnamespace = pg_my_temp_schema() "
            "FROM pg_class c WHERE c.oid = to_regclass(%s)",
            (table,),
        )
        assert cursor.fetchone() == ("t", True), f"{table} must be a TEMP table of this session"


def _rec(division, position, name, *, fighter_id=None, champion=False, change=None, day=DIC_15):
    return RankingRecord(
        fighter_id=fighter_id, promotion_id=1, division=division, rank_position=position,
        snapshot_date=day, is_champion=champion, fighter_name=name, rank_change=change,
    )


SNAPSHOT = [
    _rec("lightweight", 0, "Justin Gaethje", fighter_id=11, champion=True),
    _rec("lightweight", 1, "Diego Lopes", fighter_id=22, change=rankings.RANK_CHANGE_NEW),
    _rec("lightweight", 2, "Someone Unmatched"),
]


def _meta_rows(records, text=UPDATED):
    return [(*rankings._record_row(r), text) for r in records]


def test_meta_round_trip_and_sin_cambios_with_real_types(conn):
    _with_meta_table(conn)
    assert latest_rankings_meta_snapshot(conn, DIC_15) is None

    for record in SNAPSHOT:
        insert_ranking_meta(conn, record, UPDATED)

    latest = latest_rankings_meta_snapshot(conn, DIC_15)
    assert rankings._same_snapshot(_meta_rows(SNAPSHOT), latest)
    # One name, one arrow or the footer text differ -> not the same.
    changed = [*SNAPSHOT[:2], _rec("lightweight", 2, "Someone Else")]
    assert not rankings._same_snapshot(_meta_rows(changed), latest)
    assert not rankings._same_snapshot(_meta_rows(SNAPSHOT, "Last updated: x"), latest)


def test_meta_latest_is_the_last_snapshot_on_or_before_the_date(conn):
    _with_meta_table(conn)
    insert_ranking_meta(conn, _rec("flyweight", 1, "Old", day=DIC_8), None)
    insert_ranking_meta(conn, _rec("flyweight", 1, "New", day=DIC_15), None)

    assert latest_rankings_meta_snapshot(conn, DIC_12) == [
        ("flyweight", 1, False, "Old", None, None, None)
    ]
    assert [row[3] for row in latest_rankings_meta_snapshot(conn, DIC_15)] == ["New"]


def test_meta_delete_only_touches_that_day(conn):
    _with_meta_table(conn)
    insert_ranking_meta(conn, _rec("flyweight", 1, "Old", day=DIC_8), None)
    insert_ranking_meta(conn, _rec("flyweight", 1, "New", day=DIC_15), None)

    assert delete_rankings_meta_for_snapshot(conn, DIC_15) == 1
    assert [row[3] for row in latest_rankings_meta_snapshot(conn, DIC_15)] == ["Old"]


def test_meta_slot_is_unique_per_day(conn):
    _with_meta_table(conn)
    insert_ranking_meta(conn, _rec("flyweight", 1, "A"), None)
    with pytest.raises(psycopg2.errors.UniqueViolation):
        insert_ranking_meta(conn, _rec("flyweight", 1, "B"), None)


def test_without_migration_040_every_call_says_so(conn):
    with conn.cursor() as cursor:
        cursor.execute("SELECT to_regclass('rankings_meta')")
        if cursor.fetchone()[0] is not None:
            pytest.skip("this database already has a rankings_meta table")
    with pytest.raises(MetaTableMissing):
        latest_rankings_meta_snapshot(conn, DIC_15)
    conn.rollback()
    with pytest.raises(MetaTableMissing):
        delete_rankings_meta_for_snapshot(conn, DIC_15)
    conn.rollback()
    with pytest.raises(MetaTableMissing):
        insert_ranking_meta(conn, SNAPSHOT[0], None)


def test_media_latest_snapshot_reads_the_last_one_of_the_promotion(conn):
    _temp_media_rankings(conn)
    for record in SNAPSHOT:
        insert_ranking(conn, record)
    insert_ranking(conn, _rec("flyweight", 1, "Older", fighter_id=33, day=DIC_8))
    # Another promotion, later: never mixed in.
    insert_ranking(conn, RankingRecord(44, 2, "flyweight", 1, date(2026, 12, 20), False, "X", None))

    latest = latest_rankings_snapshot(conn, 1, DIC_15)
    assert rankings._same_snapshot([rankings._record_row(r) for r in SNAPSHOT], latest)
    assert latest_rankings_snapshot(conn, 1, DIC_12) == [
        ("flyweight", 1, False, "Older", 33, None)
    ]
    assert latest_rankings_snapshot(conn, 1, date(2026, 12, 1)) is None


MIGRATION_041 = MIGRATION.with_name("041_rankings_ufc_updated_text.sql")
MEDIA_UPDATED = "Last updated: Tuesday, Dec. 08"


def _temp_media_rankings(connection) -> None:
    """A TEMP `rankings` with the columns production has BEFORE migration 041."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            CREATE TEMP TABLE rankings (
                id SERIAL PRIMARY KEY,
                fighter_id INTEGER,
                promotion_id INTEGER,
                division TEXT NOT NULL,
                rank_position INTEGER NOT NULL,
                snapshot_date DATE NOT NULL,
                is_champion BOOLEAN NOT NULL DEFAULT FALSE,
                fighter_name TEXT,
                rank_change INTEGER,
                UNIQUE (fighter_id, promotion_id, division, snapshot_date)
            )
            """
        )
    _assert_session_temp(connection, "rankings")


def _apply_041_column(connection) -> None:
    """The ALTER of migration 041, run as written (it resolves to the TEMP table)."""
    sql = MIGRATION_041.read_text(encoding="utf-8")
    match = re.search(r"ALTER TABLE rankings\s+ADD COLUMN IF NOT EXISTS ufc_updated_text TEXT;", sql)
    assert match, "the ALTER of migration 041 not found"
    with connection.cursor() as cursor:
        cursor.execute(match.group(0))
        # Idempotent: a second run changes nothing.
        cursor.execute(match.group(0))


def test_media_text_column_round_trip_and_the_old_rows_read_as_null(conn):
    """[dat-5] Before 041 the probe says no; after it, the rows written before
    read back with NULL text and the new ones with ufc.com's line."""
    from src.scrapers.repositories.rankings import rankings_have_updated_text

    _temp_media_rankings(conn)
    assert rankings_have_updated_text(conn) is False
    insert_ranking(conn, _rec("flyweight", 1, "Old", fighter_id=33, day=DIC_8))

    _apply_041_column(conn)
    assert rankings_have_updated_text(conn) is True
    assert latest_rankings_snapshot(conn, 1, DIC_12, with_text=True) == [
        ("flyweight", 1, False, "Old", 33, None, None)
    ]

    for record in SNAPSHOT:
        insert_ranking(conn, record, with_text=True, ufc_updated_text=MEDIA_UPDATED)
    latest = latest_rankings_snapshot(conn, 1, DIC_15, with_text=True)
    rows = [(*rankings._record_row(r), MEDIA_UPDATED) for r in SNAPSHOT]
    assert rankings._same_snapshot(rows, latest)
    # The legacy read keeps its six columns.
    assert all(len(row) == 6 for row in latest_rankings_snapshot(conn, 1, DIC_15))


def test_media_upsert_also_refreshes_the_text(conn):
    _temp_media_rankings(conn)
    _apply_041_column(conn)
    record = SNAPSHOT[1]
    insert_ranking(conn, record, with_text=True, ufc_updated_text=None)
    insert_ranking(conn, record, with_text=True, ufc_updated_text=MEDIA_UPDATED)
    assert latest_rankings_snapshot(conn, 1, DIC_15, with_text=True) == [
        (*rankings._record_row(record), MEDIA_UPDATED)
    ]


def test_without_migration_041_the_legacy_read_and_insert_still_work(conn):
    from src.scrapers.repositories.rankings import rankings_have_updated_text

    _temp_media_rankings(conn)
    assert rankings_have_updated_text(conn) is False
    for record in SNAPSHOT:
        insert_ranking(conn, record)
    latest = latest_rankings_snapshot(conn, 1, DIC_15)
    assert rankings._same_snapshot([rankings._record_row(r) for r in SNAPSHOT], latest)


def test_reading_the_ufc_promotion_never_writes_it(conn):
    """get_ufc_promotion_id is a plain SELECT (dry run / sin cambios write
    nothing); only ensure_ufc_promotion creates the row."""
    from src.scrapers.repositories.rankings import ensure_ufc_promotion, get_ufc_promotion_id

    with conn.cursor() as cursor:
        cursor.execute(
            "CREATE TEMP TABLE promotions (id SERIAL PRIMARY KEY, name TEXT UNIQUE NOT NULL, slug TEXT)"
        )
    _assert_session_temp(conn, "promotions")

    assert get_ufc_promotion_id(conn) is None
    with conn.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM promotions")
        assert cursor.fetchone()[0] == 0

    created = ensure_ufc_promotion(conn)
    assert get_ufc_promotion_id(conn) == created
