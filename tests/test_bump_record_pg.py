"""bump_fighter_record against a REAL Postgres: no component of W-L-D ever drops.

THE BUG (Codex review, 15-dic-2026). The guard only compared the TOTAL
(w+l+d). So a write with more bouts could still erase a win or a loss:
- the ESPN-by-id path: stored 6-0-0, ESPN 5-2-0 (total 7 > 6) was written and a
  real win disappeared;
- a race: refresh plans 6-1-1 from 5-1-0, another process stores 5-2-0 first;
  6-1-1 still has more bouts (8 > 7) and erased that loss.
The rule now lives in the WHERE clause, against the row AS IT IS at write time:
total grows AND wins, losses and draws are each >= the stored ones.

Runs only with DATABASE_URL exported (CI integration step, a throwaway Postgres
service). Everything happens in a TEMP table that must resolve to pg_temp, so
nothing outside this connection is touched.
"""

import os

import pytest

psycopg2 = pytest.importorskip("psycopg2")
DATABASE_URL = os.environ.get("DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DATABASE_URL, reason="needs DATABASE_URL (real Postgres integration test)"
)

from src.scrapers.repositories.fighters import bump_fighter_record  # noqa: E402


@pytest.fixture()
def conn():
    connection = psycopg2.connect(DATABASE_URL)
    try:
        with connection.cursor() as cur:
            cur.execute(
                """CREATE TEMP TABLE fighters (
                       id INTEGER PRIMARY KEY, wins INTEGER, losses INTEGER,
                       draws INTEGER, updated_at TIMESTAMPTZ)"""
            )
            cur.execute(
                "SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.oid = 'fighters'::regclass"
            )
            assert cur.fetchone()[0].startswith("pg_temp")
        connection.commit()
        yield connection
    finally:
        connection.close()


def _seed(conn, wins, losses, draws):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO fighters (id, wins, losses, draws) VALUES (1, %s, %s, %s)",
            (wins, losses, draws),
        )
    conn.commit()


def _stored(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT wins, losses, draws FROM fighters WHERE id = 1")
        return cur.fetchone()


def test_more_bouts_with_every_component_up_is_written(conn):
    _seed(conn, 5, 1, 0)
    assert bump_fighter_record(conn, 1, wins=6, losses=1, draws=0) is True
    assert _stored(conn) == (6, 1, 0)


def test_more_bouts_but_one_win_less_is_refused(conn):
    """ESPN by id 5-2-0 over a stored 6-0-0: total 7 > 6, but a win would go."""
    _seed(conn, 6, 0, 0)
    assert bump_fighter_record(conn, 1, wins=5, losses=2, draws=0) is False
    assert _stored(conn) == (6, 0, 0)


def test_a_concurrent_write_is_judged_against_the_row_at_write_time(conn):
    """Planned 6-1-1 from 5-1-0; meanwhile another run stored 5-2-0. 6-1-1 has
    more bouts (8 > 7) but would erase that loss: refused."""
    _seed(conn, 5, 1, 0)
    with conn.cursor() as cur:   # the other process
        cur.execute("UPDATE fighters SET wins = 5, losses = 2, draws = 0 WHERE id = 1")
    conn.commit()
    assert bump_fighter_record(conn, 1, wins=6, losses=1, draws=1) is False
    assert _stored(conn) == (5, 2, 0)


def test_a_null_record_is_still_filled(conn):
    _seed(conn, None, None, None)
    assert bump_fighter_record(conn, 1, wins=3, losses=1, draws=0) is True
    assert _stored(conn) == (3, 1, 0)


def test_the_same_total_is_still_refused(conn):
    _seed(conn, 6, 0, 0)
    assert bump_fighter_record(conn, 1, wins=6, losses=0, draws=0) is False
    assert _stored(conn) == (6, 0, 0)
