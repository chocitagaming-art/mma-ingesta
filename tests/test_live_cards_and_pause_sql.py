"""[n-20] The SQL behind "judges" and "pause" in live_fight_stats, EXECUTED.

Merge, seal, reseal window and sample copy live in SQL, so matching its text
proves little. Every test runs the real statements in SQLite, where only the
Postgres-only bits are translated (same pattern as test_espn_live_stats), and
again in a real Postgres when TEST_DATABASE_URL is set, as in CI. There the
tables are session-local TEMP TABLEs built from the migrations themselves.

On purpose it does not read DATABASE_URL: an exported production URL can never
wake the Postgres half up.
"""

import json
import os
import pathlib
import re
import sqlite3
import time

import psycopg2
import pytest

from src.scrapers import espn_live_results
from src.scrapers.espn_live_results import LiveFight, LivePause, current_pause
from src.scrapers.repositories.live_stats import (
    get_final_stats_fight_ids,
    get_live_clock,
    insert_live_fight_stat_sample,
    prune_live_fight_stats,
    update_live_judges,
    upsert_live_fight_stats,
)

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
MIGRATIONS = pathlib.Path(__file__).resolve().parents[1] / "db" / "migrations"

FIGHT = 51
RED = {"501": {"ssl": 9}}
BLUE = {"502": {"ssl": 4}}
FIRST = {"501": [29, 29, 30], "502": [27, 27, 27]}
REORDERED = {"501": [30, 29, 29], "502": [27, 27, 27]}
LOW_BLOW = {"reason": "low_blow", "round": 2, "clock": "3:31"}


# ------------------------------------------------------------------- engines


def _dump(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _strip(stats, *keys):
    if stats is None:
        return None
    return _dump({k: v for k, v in json.loads(stats).items() if k not in keys})


def _to_sqlite(sql):
    lite = sql.replace("%s::jsonb", "canon(?)").replace("'{}'::jsonb", "'{}'")
    lite = re.sub(
        r"(COALESCE\([\w.]+, '\{\}'\))\s*\|\|\s*"
        r"(COALESCE\([\w.]+, '\{\}'\)|jsonb_build_object\('\w+', canon\(\?\)\))",
        r"merge(\1, \2)", lite,
    )
    lite = re.sub(r"stats - ARRAY\[([^\]]*)\]", r"strip(stats, \1)", lite)
    lite = lite.replace("make_interval(hours => %s)", "3600 * ?")
    lite = lite.replace("= ANY(%s)", "IN (SELECT value FROM json_each(?))")
    lite = lite.replace("%s", "?")
    # Anything Postgres-only left untranslated must fail here, not pass by luck.
    assert not re.search(r"::|ARRAY|=>|\|\|", lite), lite
    return lite


class _LiteCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, sql, params=()):
        params = [json.dumps(p) if isinstance(p, list) else p for p in params]
        self._cursor.execute(_to_sqlite(sql), params)

    def __getattr__(self, name):
        return getattr(self._cursor, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _LiteConnection:
    def __init__(self):
        self._db = sqlite3.connect(":memory:")
        self._db.create_function("NOW", 0, time.time)
        self._db.create_function("clock_timestamp", 0, time.time)
        self._db.create_function("canon", 1, lambda text: _dump(json.loads(text)))
        self._db.create_function(
            "merge", 2, lambda old, new: _dump(json.loads(old) | json.loads(new))
        )
        self._db.create_function(
            "jsonb_build_object", 2, lambda key, text: _dump({key: json.loads(text)})
        )
        self._db.create_function("strip", -1, _strip)
        columns = "state, status_name, status_detail, period, display_clock, stats"
        self._db.execute(
            f"CREATE TABLE live_fight_stats (fight_id PRIMARY KEY, {columns}, is_final, updated_at)"
        )
        self._db.execute(
            "CREATE TABLE live_fight_stat_samples "
            f"(id INTEGER PRIMARY KEY AUTOINCREMENT, fight_id, {columns}, sampled_at)"
        )

    def cursor(self):
        return _LiteCursor(self._db.cursor())

    def commit(self):
        self._db.commit()

    def close(self):
        self._db.close()


def _postgres_connection():
    connection = psycopg2.connect(TEST_DATABASE_URL)
    with connection.cursor() as cur:
        cur.execute("CREATE TEMP TABLE fights (id INTEGER PRIMARY KEY)")
        cur.execute("INSERT INTO fights VALUES (%s)", (FIGHT,))
        for name in (
            "017_live_fight_stats.sql",
            "018_live_fight_stats_is_final.sql",
            "024_live_fight_stat_samples.sql",
        ):
            ddl = (MIGRATIONS / name).read_text(encoding="utf-8")
            cur.execute(ddl.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMP TABLE"))
        for table in ("fights", "live_fight_stats", "live_fight_stat_samples"):
            cur.execute("SELECT relpersistence FROM pg_class WHERE oid = %s::regclass", (table,))
            assert cur.fetchone()[0] == "t", table
    connection.commit()
    return connection


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "postgres",
            marks=pytest.mark.skipif(
                not TEST_DATABASE_URL, reason="needs TEST_DATABASE_URL (disposable Postgres)"
            ),
        ),
    ]
)
def conn(request):
    connection = _LiteConnection() if request.param == "sqlite" else _postgres_connection()
    yield connection
    connection.close()


# ------------------------------------------------------------------- helpers


def _write(conn, stats, *, pause=None, state="in", status="STATUS_IN_PROGRESS_2",
           clock="3:31", final=False):
    upsert_live_fight_stats(
        conn, FIGHT, state, status, "detail", 2, clock, stats, final, pause=pause
    )


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


def _row(conn):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT stats, is_final, updated_at FROM live_fight_stats WHERE fight_id = %s", (FIGHT,)
        )
        row = cur.fetchone()
    return row and (_json(row[0]), bool(row[1]), row[2])


def _samples(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT stats FROM live_fight_stat_samples ORDER BY id")
        return [_json(row[0]) for row in cur.fetchall()]


def _age(conn, hours):
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE live_fight_stats SET updated_at = updated_at - make_interval(hours => %s)",
            (hours,),
        )
    conn.commit()


# --------------------------------------------------------------------- tests


def test_pause_is_stored_kept_without_figures_and_erased(conn):
    _write(conn, RED | BLUE, pause=LOW_BLOW)
    assert _row(conn)[0] == RED | BLUE | {"pause": LOW_BLOW}
    # The figures GET fails: figures stay, the pause still moves.
    _write(conn, None, pause=LOW_BLOW | {"reason": None})
    assert _row(conn)[0] == RED | BLUE | {"pause": LOW_BLOW | {"reason": None}}
    _write(conn, None)
    assert _row(conn)[0] == RED | BLUE | {"pause": None}


def test_first_row_without_figures_still_carries_the_pause(conn):
    _write(conn, None, pause=LOW_BLOW)
    assert _row(conn)[0] == {"pause": LOW_BLOW}


def test_cards_enter_a_sealed_row_without_unsealing_or_touching_it(conn):
    _write(conn, RED | BLUE, state="post", final=True)
    conn.commit()
    before = _row(conn)

    assert update_live_judges(conn, FIGHT, FIRST) == 1
    conn.commit()
    assert _row(conn) == (before[0] | {"judges": FIRST}, True, before[2])

    # Both sides are replaced at once, never mixed with the older reading.
    assert update_live_judges(conn, FIGHT, REORDERED) == 1
    conn.commit()
    assert _row(conn) == (before[0] | {"judges": REORDERED}, True, before[2])

    # Same cards again, in either key order: no write at all.
    assert update_live_judges(conn, FIGHT, REORDERED) == 0
    assert update_live_judges(conn, FIGHT, dict(reversed(REORDERED.items()))) == 0


def test_cards_without_a_live_row_create_nothing(conn):
    assert update_live_judges(conn, FIGHT, FIRST) == 0
    assert _row(conn) is None


def test_cards_enter_a_row_with_null_stats(conn):
    _write(conn, None)
    with conn.cursor() as cur:
        cur.execute("UPDATE live_fight_stats SET stats = NULL")
    assert update_live_judges(conn, FIGHT, FIRST) == 1
    assert _row(conn)[0] == {"judges": FIRST}


def test_cards_do_not_move_the_reseal_window_nor_the_pruning(conn):
    _write(conn, RED | BLUE, state="post", final=True)
    conn.commit()
    _age(conn, 3)
    update_live_judges(conn, FIGHT, FIRST)
    conn.commit()
    assert get_final_stats_fight_ids(conn, [FIGHT]) == set()  # still due for a reseal

    corrected = {"501": {"ssl": 11}}
    _write(conn, corrected, state="post", final=True)
    conn.commit()
    stats, is_final, _ = _row(conn)
    assert stats == corrected | BLUE | {"judges": FIRST, "pause": None}
    assert is_final
    assert get_final_stats_fight_ids(conn, [FIGHT]) == {FIGHT}

    _age(conn, 49)
    update_live_judges(conn, FIGHT, REORDERED)
    assert prune_live_fight_stats(conn) == 1


def test_a_late_writer_cannot_put_a_pause_on_a_sealed_row(conn):
    _write(conn, RED | BLUE, state="post", final=True)
    conn.commit()
    _write(conn, RED, pause=LOW_BLOW)
    assert _row(conn)[0] == RED | BLUE | {"pause": None}


def test_samples_never_carry_cards_nor_pause(conn):
    def step(stats, **kwargs):
        _write(conn, stats, **kwargs)
        written = insert_live_fight_stat_sample(conn, FIGHT)
        conn.commit()
        return written

    # No figures yet: a pause alone is not a sample.
    assert step(None, pause=LOW_BLOW) == 0
    assert step(RED | BLUE) == 1
    # The same reading with a pause, a reason or no pause again: no new sample.
    assert step(RED | BLUE, pause=LOW_BLOW | {"reason": None}) == 0
    assert step(RED | BLUE, pause=LOW_BLOW) == 0
    assert step(RED | BLUE) == 0
    # The final does count, once, and its cards do not.
    assert step(RED | BLUE, state="post", status="STATUS_FINAL") == 1
    update_live_judges(conn, FIGHT, FIRST)
    assert insert_live_fight_stat_sample(conn, FIGHT) == 0
    assert step(RED | BLUE, state="post", status="STATUS_FINAL") == 0
    # Figures that do move are still recorded, and clean.
    assert step({"502": {"ssl": 5}}, state="post", status="STATUS_FINAL", pause=LOW_BLOW) == 1
    assert _samples(conn) == [RED | BLUE, RED | BLUE, RED | {"502": {"ssl": 5}}]


@pytest.fixture
def new_process():
    """The */10 backup cron or the loop's relief: no memory of any pause."""
    espn_live_results.forget_pauses()
    yield espn_live_results.forget_pauses
    espn_live_results.forget_pauses()


def _pause_pass(conn, clock, *, on_top=True):
    """One pass of a writer over round 2: reads the pause, writes the row."""
    fight = LiveFight(
        competition_id="401937587", red_espn_id="1", blue_espn_id="2", red_name="", blue_name="",
        winner_espn_id=None, completed=False, state="in", method=None, end_round=2, end_time=clock,
        pause=LivePause("27866", "low_blow") if on_top else None,
    )
    pause = current_pause(conn, fight, FIGHT)
    _write(conn, RED | BLUE, pause=pause, clock=clock)
    return _row(conn)[0]["pause"]


def test_a_new_process_does_not_revive_a_discarded_pause(conn, new_process):
    for clock in ("4:41", "4:15", "3:31"):
        _pause_pass(conn, clock, on_top=clock != "4:41")
    assert _pause_pass(conn, "2:22") is None  # ran too far: forgotten unpause
    # ESPN serves the same clock to the next reader, and repeats it later.
    new_process()
    assert [_pause_pass(conn, clock) for clock in ("2:22", "2:22", "1:50")] == [None] * 3


def test_a_new_process_carries_on_with_a_pause_still_on(conn, new_process):
    assert _pause_pass(conn, "4:15")["clock"] == "4:15"  # no row yet: ESPN is trusted
    new_process()
    assert _pause_pass(conn, "3:31")["clock"] == "3:31"  # the late clock catches up
    new_process()
    assert _pause_pass(conn, "3:31")["clock"] == "3:31"
    # The delay is counted from the row, so a running clock ends it here too.
    new_process()
    assert _pause_pass(conn, "2:22") is None


def test_the_stored_clock(conn):
    assert get_live_clock(conn, FIGHT) is None
    _write(conn, None, clock="3:31")
    assert get_live_clock(conn, FIGHT) == (2, "3:31", False)
    _write(conn, None, clock="3:31", pause=LOW_BLOW)
    assert get_live_clock(conn, FIGHT) == (2, "3:31", True)
    # A row of the code before [n-20] has no "pause" key.
    with conn.cursor() as cur:
        cur.execute("UPDATE live_fight_stats SET stats = NULL")
    assert get_live_clock(conn, FIGHT) == (2, "3:31", False)
