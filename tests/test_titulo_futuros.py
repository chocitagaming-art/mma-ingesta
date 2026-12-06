"""Title flag of FUTURE bouts, from ufc.com [b-futuros].

How ufc.com marks a title bout on an event page: the bout's class text says
"Flyweight Title Bout" instead of "Flyweight Bout". upcoming_events already
reads it, and UFC 336's Van-Kape and Prates-Morales are stored true from it
(SELECT on 7-dic-2026). One read of /event/ufc-335 that day, with the bot UA:
Oliveira-Lopes says "Lightweight Bout" and Pereira-Pavlovich "Heavyweight
Bout", and no other element of their blocks (icon, award, rank) marks a belt,
so ufc.com does NOT present either one as a title fight.

What was missing is the other half of the owner's choice, "sin pisar lo que
diga UFCStats cuando llegue": once a bout is fought, backfill_results writes
the flag UFCStats states (its bout label), and ufc.com keeps listing the card
for a day or two — every morning its pre-fight class text would overwrite it.
So upsert_upcoming_fight leaves is_title_fight alone on a bout with a result.
"""

from __future__ import annotations

import sqlite3

import pytest
from bs4 import BeautifulSoup

from src.scrapers.repositories.fights import UpcomingFightRecord, upsert_upcoming_fight
from src.scrapers.upcoming_events import _parse_bouts


def _bout_html(fmid: str, red: str, blue: str, class_text: str) -> str:
    # The shape of the real ufc.com markup (mobile + desktop class blocks).
    return f"""
<div class="c-listing-fight" data-fmid="{fmid}">
  <div class="c-listing-fight__class c-listing-fight__class--mobile">
    <div class="c-listing-fight__corner-rank"><span>#3</span></div>
    <div class="c-listing-fight__class-text">{class_text}</div>
  </div>
  <div class="c-listing-fight__corner-name c-listing-fight__corner-name--red">
    <span class="c-listing-fight__corner-given-name">{red.split()[0]}</span>
    <span class="c-listing-fight__corner-family-name">{red.split()[1]}</span>
  </div>
  <div class="c-listing-fight__corner-name c-listing-fight__corner-name--blue">
    <span class="c-listing-fight__corner-given-name">{blue.split()[0]}</span>
    <span class="c-listing-fight__corner-family-name">{blue.split()[1]}</span>
  </div>
</div>"""


@pytest.mark.parametrize(
    ("class_text", "expected"),
    [
        ("Flyweight Title Bout", True),  # UFC 336, Van-Kape, as read on 7-dic
        ("Interim Lightweight Title Bout", True),
        ("Lightweight Bout", False),  # UFC 335, Oliveira-Lopes, as read on 7-dic
        ("Heavyweight Bout", False),  # UFC 335, Pereira-Pavlovich, as read on 7-dic
        ("Women&#039;s Bantamweight Bout", False),
    ],
)
def test_ufc_com_marks_a_title_only_in_the_class_text(class_text, expected):
    html = f"<html><body>{_bout_html('13231', 'Joshua Van', 'Manel Kape', class_text)}</body></html>"
    (bout,) = _parse_bouts(BeautifulSoup(html, "lxml"), "ufc-336")
    assert bout.is_title is expected
    if expected:
        assert bout.scheduled_rounds == 5


# ------------------------------------------- the flag of a fought bout is UFCStats'


def _title_case(fakedb) -> str:
    conn = fakedb.Connection(lambda sql, params=None: [(1,)])
    upsert_upcoming_fight(
        conn,
        UpcomingFightRecord(
            event_id=1097, fighter_red_id=1, fighter_blue_id=2,
            fighter_red_name="Charles Oliveira", fighter_blue_name="Diego Lopes",
            weight_class="Lightweight", scheduled_rounds=5, bout_order=1,
            card_segment="main", source="ufc.com", source_id="13207",
            is_title_fight=False,
        ),
    )
    ((sql, params),) = conn.cursors[0].executed
    flat = " ".join(sql.split())
    assert flat.count("%s") == len(params) == 13, "positional contract unchanged"
    clause = flat.split("is_title_fight = ", 1)[1].split(", status = NULL", 1)[0]
    return clause


def _eval(clause: str, stored: dict, arg):
    """Evaluate the real SET expression with data (SQLite stands in for
    Postgres: same CASE / COALESCE semantics for these columns)."""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE fights (winner_id, method, is_title_fight)")
    row = {"winner_id": None, "method": None, "is_title_fight": False, **stored}
    db.execute(
        "INSERT INTO fights VALUES (?, ?, ?)",
        (row["winner_id"], row["method"], row["is_title_fight"]),
    )
    ((value,),) = db.execute(
        f"SELECT {clause.replace('%s', '?')} FROM fights", (arg,)
    ).fetchall()
    return None if value is None else bool(value)


def test_before_the_fight_ufc_com_decides(fakedb):
    clause = _title_case(fakedb)
    # ufc.com announces the belt: true.
    assert _eval(clause, {"is_title_fight": False}, True) is True
    # ufc.com drops it (title fight downgraded): false again.
    assert _eval(clause, {"is_title_fight": True}, False) is False
    # NULL argument = unknown: keep what is stored.
    assert _eval(clause, {"is_title_fight": True}, None) is True


def test_after_the_fight_ufc_com_never_overwrites_ufcstats(fakedb):
    clause = _title_case(fakedb)
    # UFCStats said title (backfill_results); ufc.com's relisted card says
    # "Lightweight Bout": the stored true stays.
    assert _eval(clause, {"winner_id": 7, "is_title_fight": True}, False) is True
    # And the other way round: UFCStats said NO title; ufc.com cannot re-set it.
    assert _eval(clause, {"method": "KO/TKO", "is_title_fight": False}, True) is False


def test_the_old_blind_coalesce_is_gone(fakedb):
    """Until 7-dic the conflict branch was a bare COALESCE(%s, stored): a fought
    bout's flag followed ufc.com's class text every morning."""
    clause = _title_case(fakedb)
    assert clause.startswith("CASE")
    assert "fights.winner_id IS NOT NULL OR fights.method IS NOT NULL" in clause
