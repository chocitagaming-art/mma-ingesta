"""[n-17] A no-contest method WITH a winner is a contradiction, not a result.

Fight 21843 (Montague beat Cavalcanti, 12-dic-2026): that night UFCStats listed
it as 'CNC' and backfill_results stored it with the winner set. UFCStats then
corrected it to 'SUB - Kimura' R2 2:20 and nothing ever read it again: 'CNC' is
neither NULL nor an ESPN provisional code, so the bout counted as settled and
the event stopped qualifying. The web showed "Gana Montague" and "Sin resultado"
at once, until the row was fixed by hand.

Measured the same day: it was the only one of the 35 'CNC' rows with a winner.
The other 34, and every 'Overturned*' row, have winner NULL and are real no
contests: those must stay settled.

The SQL runs for real, on SQLite in memory. No network, no real DB.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import date
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from src.scrapers import backfill_results
from src.scrapers.backfill_results import (
    BACKFILL_WINDOW_DAYS,
    NO_CONTEST_SETTLE_DAYS,
    _Bout,
    _fill_event,
    _get_bouts,
    _is_no_contest,
    events_needing_results_sql,
)

EVENT_ID, FIGHT_ID = 1097, 21843
MONTAGUE, CAVALCANTI = 501, 502
EVENT_URL = "http://ufcstats.com/event-details/aaaa"
FIGHT_URL = "http://ufcstats.com/fight-details/bbbb"
MONTAGUE_HREF = "http://ufcstats.com/fighter-details/1111"
CAVALCANTI_HREF = "http://ufcstats.com/fighter-details/2222"

SCHEMA = """
CREATE TABLE events (id INTEGER PRIMARY KEY, name TEXT, event_date TEXT, source TEXT);
CREATE TABLE fights (
    id INTEGER PRIMARY KEY, event_id INTEGER, status TEXT, method TEXT,
    referee TEXT, winner_id INTEGER, end_round INTEGER, end_time TEXT,
    fighter_red_id INTEGER, fighter_blue_id INTEGER,
    fighter_red_name TEXT, fighter_blue_name TEXT
);
CREATE TABLE fighters (id INTEGER PRIMARY KEY, name TEXT, nickname TEXT, source_id TEXT);
CREATE TABLE fight_stats (fight_id INTEGER, fighter_id INTEGER);
CREATE TABLE fight_stats_rounds (fight_id INTEGER, fighter_id INTEGER, round INTEGER);
CREATE TABLE fight_scorecards (fight_id INTEGER, judge TEXT);
"""


class _Cursor:
    """psycopg2-like cursor over SQLite (%s -> ?, = ANY(array) -> json_each)."""

    def __init__(self, cursor, log):
        self._cursor, self._log = cursor, log

    def execute(self, sql, params=None):
        self._log.append(" ".join(sql.split()))
        sql = sql.replace("= ANY(%s)", "IN (SELECT value FROM json_each(%s))")
        values = [json.dumps(p) if isinstance(p, list) else p for p in params or ()]
        self._cursor.execute(sql.replace("%s", "?"), values)

    def fetchall(self):
        return self._cursor.fetchall()

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Connection:
    """One past ufc.com event holding one fully consolidated bout.

    Referee, stats and both rounds are in place on purpose: nothing but the
    result itself can bring the bout back.
    """

    def __init__(self, method="CNC", winner_id=MONTAGUE, days_ago=1, end_time="2:08"):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(SCHEMA)
        self.log: list[str] = []
        self.db.execute(
            "INSERT INTO events VALUES (?, 'UFC 335', date('now', ?), 'ufc.com')",
            (EVENT_ID, f"-{days_ago} day"),
        )
        self.db.execute(
            "INSERT INTO fights VALUES (?, ?, NULL, ?, 'Herb Dean', ?, 2, ?, ?, ?,"
            " 'Michelle Montague', 'Luana Cavalcanti')",
            (FIGHT_ID, EVENT_ID, method, winner_id, end_time, MONTAGUE, CAVALCANTI),
        )
        for fighter_id in (MONTAGUE, CAVALCANTI):
            self.db.execute("INSERT INTO fight_stats VALUES (?, ?)", (FIGHT_ID, fighter_id))
            for number in (1, 2):
                self.db.execute(
                    "INSERT INTO fight_stats_rounds VALUES (?, ?, ?)",
                    (FIGHT_ID, fighter_id, number),
                )

    def cursor(self, cursor_factory=None):
        return _Cursor(self.db.cursor(), self.log)

    def row(self):
        return self.db.execute(
            "SELECT method, winner_id, end_round, end_time FROM fights WHERE id = ?", (FIGHT_ID,)
        ).fetchone()

    def event_date(self):
        """A date, as psycopg2 returns events.event_date."""
        return date.fromisoformat(
            self.db.execute("SELECT event_date FROM events WHERE id = ?", (EVENT_ID,)).fetchone()[0]
        )

    def writes(self):
        return [sql for sql in self.log if sql.startswith(("UPDATE", "INSERT", "DELETE"))]

    def qualifying_events(self):
        """The DAILY query (source + 60-day window), not the manual one."""
        sql, params = events_needing_results_sql()
        sql = sql.replace("CURRENT_DATE - (%s * INTERVAL '1 day')", "date('now', '-' || %s || ' day')")
        assert "INTERVAL" not in sql
        return [row[0] for row in self.db.execute(sql.replace("%s", "?"), params).fetchall()]


class _Client:
    def __init__(self, pages):
        self._pages = pages
        self.fetched: list[str] = []

    def fetch(self, url):
        self.fetched.append(url)
        return SimpleNamespace(soup=BeautifulSoup(self._pages[url], "lxml"))


def _client(method, statuses, detail="", end_round=2, end_time="2:20"):
    """UFCStats' event row + fight page. ``statuses`` are the two page flags."""
    detail_p = f"<p>{detail}</p>" if detail else ""
    event = f"""
    <table><tbody><tr data-link="{FIGHT_URL}">
      <td><p>win</p></td>
      <td><p><a href="{MONTAGUE_HREF}">Michelle Montague</a></p>
          <p><a href="{CAVALCANTI_HREF}">Luana Cavalcanti</a></p></td>
      <td></td><td></td><td></td><td></td>
      <td><p>Women's Bantamweight</p></td>
      <td><p>{method}</p>{detail_p}</td>
      <td><p>{end_round}</p></td><td><p>{end_time}</p></td>
    </tr></tbody></table>"""
    people = "".join(
        f"""<div class="b-fight-details__person">
          {f'<i class="b-fight-details__person-status">{status}</i>' if status is not None else ''}
          <h3 class="b-fight-details__person-name"><a href="{href}">{name}</a></h3></div>"""
        for (href, name), status in zip(
            [(MONTAGUE_HREF, "Michelle Montague"), (CAVALCANTI_HREF, "Luana Cavalcanti")],
            statuses,
            strict=True,
        )
    )
    return _Client({EVENT_URL: event, FIGHT_URL: f"<html><body>{people}</body></html>"})


@pytest.fixture(autouse=True)
def _no_label_column(monkeypatch):
    monkeypatch.setattr(backfill_results, "fights_have_bout_label", lambda _conn: False)


def _run(connection, client, dry_run=False):
    counts: Counter = Counter()
    bouts = _get_bouts(connection, EVENT_ID)
    _fill_event(
        connection, client, None, EVENT_ID, bouts, EVENT_URL, counts, dry_run,
        event_date=connection.event_date(),
    )
    return counts


# ------------------------------------------------------------- what is settled


@pytest.mark.parametrize("method", ["CNC", "NC", "Overturned", "Overturned - Punches", "cnc"])
def test_no_contest_with_a_winner_is_not_settled(method):
    bout = _Bout(1, 101, 102, "A", "B", method=method, winner_id=101)
    assert _is_no_contest(method)
    assert bout.needs_result() is True
    assert _Connection(method=method).qualifying_events() == [EVENT_ID]


@pytest.mark.parametrize("method", ["CNC", "Overturned", "Overturned - Arm Triangle"])
def test_a_real_no_contest_stays_settled(method):
    """The 34 'CNC' and every 'Overturned*' row: winner NULL, nothing to re-read."""
    assert _Bout(1, 101, 102, "A", "B", method=method).needs_result() is False
    connection = _Connection(method=method, winner_id=None)
    assert connection.qualifying_events() == []
    client = _client("SUB", ("W", "L"), detail="Kimura")
    _run(connection, client)
    assert client.fetched == [EVENT_URL]  # the fight page is not even opened
    assert connection.writes() == []


@pytest.mark.parametrize(
    "method", ["SUB - Kimura", "U-DEC", "KO/TKO - Punches", "Other", "Could Not Continue", "DQ - Elbow"]
)
def test_any_other_settled_method_with_a_winner_is_not_reopened(method):
    assert not _is_no_contest(method)
    assert _Bout(1, 101, 102, "A", "B", method=method, winner_id=101).needs_result() is False
    assert _Connection(method=method).qualifying_events() == []


def test_the_contradiction_stays_inside_the_60_day_window():
    assert BACKFILL_WINDOW_DAYS == 60
    assert _Connection(days_ago=59).qualifying_events() == [EVENT_ID]
    assert _Connection(days_ago=61).qualifying_events() == []


def test_get_bouts_reads_the_stored_winner():
    assert _get_bouts(_Connection(), EVENT_ID)[0].winner_id == MONTAGUE
    assert _get_bouts(_Connection(winner_id=None), EVENT_ID)[0].winner_id is None


# ------------------------------------------------------------- the second read


def test_the_corrected_result_replaces_the_provisional_one():
    """21843 as it happened: CNC 2:08 stored, then UFCStats says SUB Kimura 2:20."""
    connection = _Connection()
    counts = _run(connection, _client("SUB", ("W", "L"), detail="Kimura"))
    assert connection.row() == ("SUB - Kimura", MONTAGUE, 2, "2:20")
    assert counts["bouts_filled"] == 1
    assert counts["no_contest_winner_fixed"] == 1
    assert connection.qualifying_events() == []  # settled: no more daily passes


def test_the_corrected_result_can_change_the_winner():
    connection = _Connection(winner_id=CAVALCANTI)
    _run(connection, _client("SUB", ("W", "L"), detail="Kimura"))
    assert connection.row() == ("SUB - Kimura", MONTAGUE, 2, "2:20")


def test_an_explicit_nc_on_both_fighters_clears_the_stale_winner():
    connection = _Connection(days_ago=NO_CONTEST_SETTLE_DAYS)
    counts = _run(connection, _client("Overturned", ("NC", "NC")))
    assert connection.row() == ("Overturned", None, 2, "2:20")
    assert counts["no_contest_winner_cleared"] == 1
    assert connection.qualifying_events() == []


def test_a_fresh_no_contest_never_clears_the_winner():
    """UFCStats may still be editing the page: a cleared winner is never read
    again, so the right one would be lost for good."""
    connection = _Connection(days_ago=NO_CONTEST_SETTLE_DAYS - 1)
    counts = _run(connection, _client("CNC", ("NC", "NC")))
    assert connection.row() == ("CNC", MONTAGUE, 2, "2:08")
    assert connection.writes() == []
    assert counts["no_contest_winner_left"] == 1
    assert connection.qualifying_events() == [EVENT_ID]


def test_a_temporary_no_contest_recovers_when_the_page_is_corrected():
    """The whole night, starting from ESPN's result: two passes read CNC with
    NC/NC and the third one the corrected page. The winner is never lost."""
    connection = _Connection(method="Submission")
    temporary = _client("CNC", ("NC", "NC"))
    for _ in range(2):
        _run(connection, temporary)
        assert connection.row() == ("CNC", MONTAGUE, 2, "2:20")
        assert connection.qualifying_events() == [EVENT_ID]
    _run(connection, _client("SUB", ("W", "L"), detail="Kimura"))
    assert connection.row() == ("SUB - Kimura", MONTAGUE, 2, "2:20")


def test_without_the_event_date_the_winner_is_never_cleared():
    connection = _Connection(days_ago=NO_CONTEST_SETTLE_DAYS)
    counts: Counter = Counter()
    bouts = _get_bouts(connection, EVENT_ID)
    _fill_event(
        connection, _client("CNC", ("NC", "NC")), None, EVENT_ID, bouts, EVENT_URL, counts, False
    )
    assert connection.row()[:2] == ("CNC", MONTAGUE)
    assert counts["no_contest_winner_left"] == 1


def test_nc_flags_next_to_a_real_method_touch_nothing():
    """UFCStats contradicts itself (half-edited page): it settles nothing, at any
    age, and the next pass reads the corrected page."""
    connection = _Connection(days_ago=NO_CONTEST_SETTLE_DAYS)
    counts = _run(connection, _client("SUB", ("NC", "NC"), detail="Kimura"))
    assert connection.row() == ("CNC", MONTAGUE, 2, "2:08")
    assert connection.writes() == []
    assert counts["no_contest_winner_left"] == 1
    _run(connection, _client("SUB", ("W", "L"), detail="Kimura"))
    assert connection.row() == ("SUB - Kimura", MONTAGUE, 2, "2:20")


def test_a_cnc_that_still_flags_a_winner_is_left_as_it_is():
    connection = _Connection()
    counts = _run(connection, _client("CNC", ("W", "L")))
    assert connection.row() == ("CNC", MONTAGUE, 2, "2:08")
    assert connection.writes() == []
    assert counts["bouts_filled"] == 0
    assert counts["no_contest_winner_left"] == 1
    assert connection.qualifying_events() == [EVENT_ID]  # asked again tomorrow


@pytest.mark.parametrize(
    "statuses", [(None, None), ("", ""), ("NC", None), (None, "NC"), ("NC", ""), ("NC", "L"), ("D", "D")]
)
@pytest.mark.parametrize(("method", "detail"), [("CNC", ""), ("SUB", "Kimura")])
def test_a_page_without_readable_flags_never_touches_the_row(method, detail, statuses):
    connection = _Connection(days_ago=NO_CONTEST_SETTLE_DAYS)
    counts = _run(connection, _client(method, statuses, detail=detail))
    assert connection.row() == ("CNC", MONTAGUE, 2, "2:08")
    assert connection.writes() == []
    assert counts["no_contest_winner_left"] == 1


def test_a_page_without_a_method_never_touches_the_row():
    connection = _Connection(days_ago=NO_CONTEST_SETTLE_DAYS)
    _run(connection, _client("", ("NC", "NC")))
    assert connection.row() == ("CNC", MONTAGUE, 2, "2:08")
    assert connection.writes() == []


@pytest.mark.parametrize(
    ("method", "detail", "statuses", "counter"),
    [("SUB", "Kimura", ("W", "L"), "no_contest_winner_fixed"),
     ("CNC", "", ("NC", "NC"), "no_contest_winner_cleared")],
)
def test_dry_run_reports_and_writes_nothing(method, detail, statuses, counter):
    connection = _Connection(days_ago=NO_CONTEST_SETTLE_DAYS)
    counts = _run(connection, _client(method, statuses, detail=detail), dry_run=True)
    assert connection.row() == ("CNC", MONTAGUE, 2, "2:08")
    assert connection.writes() == []
    assert (counts[counter], counts["bouts_filled"]) == (1, 1)


def test_the_update_does_not_touch_a_row_fixed_in_the_meantime():
    """The bout was read as CNC, but somebody fixes it before our UPDATE."""
    connection = _Connection()
    bouts = _get_bouts(connection, EVENT_ID)
    connection.db.execute("UPDATE fights SET method = 'SUB - Armbar', end_time = '2:19'")
    counts: Counter = Counter()
    _fill_event(
        connection, _client("SUB", ("W", "L"), detail="Kimura"), None, EVENT_ID, bouts,
        EVENT_URL, counts, False,
    )
    assert connection.row() == ("SUB - Armbar", MONTAGUE, 2, "2:19")
    assert counts["bouts_filled"] == 0
