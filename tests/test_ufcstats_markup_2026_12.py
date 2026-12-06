"""ufcstats.com markup served since ~2026-11-27 (Issue #157).

Once the new anti-bot challenge was solved (test_ufcstats_challenge.py), the
smoke test showed two more changes in the pages themselves:

  1. Event card rows: ``<tr data-link="http://ufcstats.com/fight-details/X">``
     became ``<tr data-href="/fight-details/X">`` (relative). Every parser that
     selected ``tr[data-link]`` read 0 fights from a real event page.
  2. Fight-details "Per round" tables: the "Round N" marker used to be a
     ``<thead class="...__table-row_type_head">`` inside the tbody; now it is a
     ``<tbody class="b-fight-details__table-row_type_head">`` and each round's
     data row sits in its own following ``<tbody>``. parse_fight_stats_rounds
     looked for the thead marker and returned 0 rows.

Fixtures are the real pages fetched on 2026-12-06 through UfcStatsClient
(UFC Fight Night: Adesanya vs. Kopylov, 2026-12-05; Satybaldiev vs.
Gnizditskiy, won in R2 4:03). The old markup stays covered by
test_round_stats.py, test_backfill_event_fights.py and friends.
"""

from __future__ import annotations

from pathlib import Path

from bs4 import BeautifulSoup

from src.scrapers.backfill_results import _winner_name_from_soup
from src.scrapers.config import Settings
from src.scrapers.parsers.fights import (
    FIGHT_ROW_SELECTOR,
    fight_row_detail_url,
    parse_event_fights,
    parse_fight_stats,
    parse_fight_stats_rounds,
)
from src.scrapers.recover_winners_eventpage import _extract_row_result


FIXTURES = Path(__file__).parent / "fixtures"
EVENT_PAGE = FIXTURES / "ufcstats_event_2026_12_adesanya_kopylov.html"
FIGHT_PAGE = FIXTURES / "ufcstats_fight_2026_12_satybaldiev_gnizditskiy.html"

SATYBALDIEV = "/fighter-details/02f484417a6fa69d"
GNIZDITSKIY = "/fighter-details/057a241e4ba90c4d"


def _settings() -> Settings:
    return Settings(database_url="postgresql://test", anthropic_api_key=None)


def _soup(path: Path) -> BeautifulSoup:
    return BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")


# ------------------------------------------------------------ event card


def test_event_page_card_rows_are_found_with_data_href():
    rows = _soup(EVENT_PAGE).select(FIGHT_ROW_SELECTOR)
    assert len(rows) == 14


def _row_of(fight_id: str):
    wanted = f"/fight-details/{fight_id}"
    rows = _soup(EVENT_PAGE).select(FIGHT_ROW_SELECTOR)
    return next(r for r in rows if r.get("data-href") == wanted)


def test_fight_row_detail_url_is_absolute_like_the_old_data_link():
    headliner = _soup(EVENT_PAGE).select(FIGHT_ROW_SELECTOR)[0]
    # Same absolute form the old data-link carried, so stored URLs keep matching.
    assert fight_row_detail_url(headliner) == "http://ufcstats.com/fight-details/87d213d3fe0bfe05"


def test_parse_event_fights_reads_the_whole_new_card():
    fights = parse_event_fights(_soup(EVENT_PAGE), _settings())

    assert len(fights) == 14
    headliner = fights[0]  # Adesanya vs. Kopylov
    assert headliner.source_id == "/fight-details/87d213d3fe0bfe05"
    names = {headliner.red_name, headliner.blue_name}
    assert names == {"Israel Adesanya", "Roman Kopylov"}
    assert fights[0].method == "U-DEC"
    assert fights[0].end_round == 5
    assert all(f.source_id.startswith("/fight-details/") for f in fights)
    assert all(f.red_source_id and f.blue_source_id for f in fights)
    assert all(f.method and f.end_round and f.end_time for f in fights)
    # The event page only says THAT someone won (one green flag); the winner is
    # read from each fight's own page (backfill_results), as with the old markup.

    bout = next(f for f in fights if f.source_id == "/fight-details/0e287c6363802ad6")
    assert {bout.red_source_id, bout.blue_source_id} == {SATYBALDIEV, GNIZDITSKIY}
    assert bout.method == "KO/TKO - Punches"
    assert bout.end_round == 2
    assert bout.end_time == "4:03"


def test_recover_winners_reads_the_new_row():
    row = _row_of("0e287c6363802ad6")
    fight_src, winner_src, status = _extract_row_result(row)
    assert fight_src == "/fight-details/0e287c6363802ad6"
    assert winner_src == SATYBALDIEV
    assert status == "decided"


# ------------------------------------------------------------ fight page


def test_winner_is_read_off_the_new_fight_page():
    assert _winner_name_from_soup(_soup(FIGHT_PAGE)) == "Uran Satybaldiev"


def test_fight_totals_still_sum_the_rounds():
    parsed = parse_fight_stats(_soup(FIGHT_PAGE))
    by_fighter = {p.fighter_source_id: p.stats for p in parsed}
    assert by_fighter[SATYBALDIEV]["sig_strikes_landed"] == 34
    assert by_fighter[SATYBALDIEV]["sig_strikes_attempted"] == 73
    assert by_fighter[GNIZDITSKIY]["sig_strikes_landed"] == 22


def test_per_round_stats_read_the_tbody_round_markers():
    rounds = parse_fight_stats_rounds(_soup(FIGHT_PAGE))

    assert sorted((r.fighter_source_id, r.round) for r in rounds) == sorted(
        [(SATYBALDIEV, 1), (GNIZDITSKIY, 1), (SATYBALDIEV, 2), (GNIZDITSKIY, 2)]
    )
    sat = {r.round: r.stats for r in rounds if r.fighter_source_id == SATYBALDIEV}
    assert (sat[1]["sig_strikes_landed"], sat[1]["sig_strikes_attempted"]) == (16, 40)
    assert (sat[2]["sig_strikes_landed"], sat[2]["sig_strikes_attempted"]) == (18, 33)
    assert sat[1]["control_time_seconds"] == 175  # 2:55
    # Rounds add up to the fight total parse_fight_stats reports.
    assert sat[1]["sig_strikes_landed"] + sat[2]["sig_strikes_landed"] == 34


def _fight_page_without_round_1() -> BeautifulSoup:
    """The real fight page with Round 1 cut out of the per-round 'KD' table.

    Only the Round 2 marker and its data <tbody> remain, so the row's position
    (1st) and the round written in its marker (2) disagree: the round can only
    come out right if it is read from the <tbody> marker.
    """
    soup = _soup(FIGHT_PAGE)
    marker = soup.find(
        "tbody",
        class_="b-fight-details__table-row_type_head",
    )
    assert "Round 1" in marker.get_text(" ", strip=True)
    data = marker.find_next_sibling("tbody")
    marker.decompose()
    data.decompose()
    return soup


def test_per_round_number_comes_from_the_tbody_marker_not_the_row_position():
    rounds = parse_fight_stats_rounds(_fight_page_without_round_1())

    assert sorted((r.fighter_source_id, r.round) for r in rounds) == sorted(
        [(SATYBALDIEV, 2), (GNIZDITSKIY, 2)]
    )
    sat = next(r for r in rounds if r.fighter_source_id == SATYBALDIEV)
    assert sat.stats["sig_strikes_landed"] == 18
    assert sat.stats["sig_strikes_attempted"] == 33


def test_a_row_that_does_not_point_at_a_fight_is_not_a_card_row():
    soup = BeautifulSoup(
        '<table><tr data-link="http://ufcstats.com/event-details/abc"><td>x</td></tr>'
        '<tr data-href="/fight-details/def"><td>y</td></tr></table>',
        "lxml",
    )
    rows = soup.select(FIGHT_ROW_SELECTOR)
    assert [fight_row_detail_url(r) for r in rows] == [
        None,
        "http://ufcstats.com/fight-details/def",
    ]
