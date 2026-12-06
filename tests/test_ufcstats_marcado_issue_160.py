"""UFCStats markup as served since ~27-nov-2026 (Issues #157, #160).

Besides the anti-bot challenge, two parts of the pages changed the same week:

* event page: a fight row carries ``data-href="/fight-details/<id>"`` (relative)
  instead of ``data-link="http://ufcstats.com/fight-details/<id>"``, so
  ``tr[data-link]`` matched nothing and all 16 bouts of event 1105 came out as
  "no ufcstats fight";
* fight page: the "Round N" marker of the per-round tables is a
  ``<tbody class="b-fight-details__table-row_type_head">`` (each round's data
  row in its own ``<tbody>``) instead of a ``<thead>`` sibling, so the per-round
  breakdown parsed 0 rows.

The structures below are copied from the real pages of event 1105 (Garry vs
Amosov, fight 31241b65fa0fe5a4), trimmed to the cells the parsers read. The
legacy markup keeps its own tests in test_round_stats.py and friends.
"""

from bs4 import BeautifulSoup

from src.scrapers.config import Settings
from src.scrapers.parsers.fights import (
    FIGHT_ROW_SELECTOR,
    fight_row_detail_url,
    parse_event_fights,
    parse_fight_stats,
    parse_fight_stats_rounds,
)
from src.scrapers.recover_winners_eventpage import _extract_row_result

SETTINGS = Settings(database_url="postgresql://test", anthropic_api_key=None)

GARRY = "/fighter-details/442c9011034ae1fd"
AMOSOV = "/fighter-details/f139d6836efd43dd"


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


EVENT_ROW_NEW = f"""
<html><body><table class="b-fight-details__table">
<tbody class="b-fight-details__table-body">
<tr class="b-fight-details__table-row b-fight-details__table-row__hover row-clickable"
    data-href="/fight-details/31241b65fa0fe5a4">
  <td><p><a class="b-flag b-flag_style_green" href="/fight-details/31241b65fa0fe5a4">
      <i class="b-flag__inner"><i class="b-flag__text">Win</i></i></a></p></td>
  <td><p><a href="{GARRY}">Ian Machado Garry</a></p>
      <p><a href="{AMOSOV}">Yaroslav Amosov</a></p></td>
  <td><p>1</p><p>0</p></td>
  <td><p>50</p><p>16</p></td>
  <td><p>0</p><p>2</p></td>
  <td><p>0</p><p>0</p></td>
  <td><p>Welterweight<br/><img alt="PERF" class="bonus-icon"
      src="/static/img/perf.png"/></p></td>
  <td><p>KO/TKO</p><p>Punches</p></td>
  <td><p>4</p></td>
  <td><p>3:48</p></td>
</tr>
</tbody></table></body></html>
"""


def test_event_rows_with_relative_data_href_are_parsed():
    fights = parse_event_fights(_soup(EVENT_ROW_NEW), SETTINGS)

    assert len(fights) == 1
    fight = fights[0]
    # Same absolute form the DB and every caller already use for data-link rows.
    assert fight.detail_url == "http://ufcstats.com/fight-details/31241b65fa0fe5a4"
    assert fight.source_id == "/fight-details/31241b65fa0fe5a4"
    assert {fight.red_name, fight.blue_name} == {"Ian Machado Garry", "Yaroslav Amosov"}
    assert fight.method == "KO/TKO - Punches"
    assert fight.end_round == 4
    assert fight.end_time == "3:48"


def test_fight_row_helpers_accept_both_attributes():
    legacy = _soup('<table><tr data-link="http://ufcstats.com/fight-details/abc"><td></td></tr></table>')
    current = _soup('<table><tr data-href="/fight-details/abc"><td></td></tr></table>')
    for soup in (legacy, current):
        rows = soup.select(FIGHT_ROW_SELECTOR)
        assert len(rows) == 1
        assert fight_row_detail_url(rows[0]) == "http://ufcstats.com/fight-details/abc"


def test_recover_winners_reads_the_new_rows():
    row = _soup(EVENT_ROW_NEW).select_one(FIGHT_ROW_SELECTOR)
    fight_src, winner_src, status = _extract_row_result(row)
    assert fight_src == "/fight-details/31241b65fa0fe5a4"
    assert winner_src == GARRY
    assert status == "decided"


def _round_block(number: int, garry: tuple[str, ...], amosov: tuple[str, ...]) -> str:
    # garry/amosov: KD, Sig. str., Sig. str. %, Total str., Td, Td %, Sub. att,
    # Rev., Ctrl
    cells = "".join(f"<td><p>{g}</p><p>{a}</p></td>" for g, a in zip(garry, amosov))
    return f"""
 <tbody class="b-fight-details__table-row_type_head">
  <tr><th class="b-fight-details__table-col" colspan="10">Round {number}</th></tr>
 </tbody>
 <tbody>
  <tr class="b-fight-details__table-row">
   <td><p><a href="{GARRY}">Ian Machado Garry</a></p>
       <p><a href="{AMOSOV}">Yaroslav Amosov</a></p></td>
   {cells}
  </tr>
 </tbody>"""


_ROUND_1 = _round_block(
    1,
    ("0", "7 of 20", "35%", "14 of 27", "0 of 0", "---", "0", "0", "0:00"),
    ("0", "5 of 17", "29%", "9 of 22", "2 of 6", "33%", "1", "0", "1:30"),
)
_ROUND_2 = _round_block(
    2,
    ("1", "5 of 17", "29%", "6 of 18", "0 of 0", "---", "0", "0", "0:10"),
    ("0", "3 of 14", "21%", "5 of 15", "1 of 3", "33%", "0", "0", "0:00"),
)

FIGHT_PAGE_NEW = f"""
<html><body>
<section class="b-fight-details__section js-fight-section">
<table style="width: 745px">
 <thead class="b-fight-details__table-head"><tr>
  <th>Fighter</th><th>KD</th><th>Sig. str.</th><th>Sig. str. %</th><th>Total str.</th>
  <th>Td</th><th>Td %</th><th>Sub. att</th><th>Rev.</th><th>Ctrl</th></tr></thead>
 <tbody class="b-fight-details__table-body"><tr class="b-fight-details__table-row">
  <td><p><a href="{GARRY}">Ian Machado Garry</a></p>
      <p><a href="{AMOSOV}">Yaroslav Amosov</a></p></td>
  <td><p>1</p><p>0</p></td><td><p>12 of 37</p><p>8 of 31</p></td>
  <td><p>32%</p><p>25%</p></td>
  <td><p>20 of 45</p><p>14 of 37</p></td><td><p>0 of 0</p><p>3 of 9</p></td>
  <td><p>---</p><p>33%</p></td>
  <td><p>0</p><p>1</p></td><td><p>0</p><p>0</p></td><td><p>0:10</p><p>1:30</p></td>
 </tr></tbody>
</table>
</section>
<section class="b-fight-details__section js-fight-section">
<table class="b-fight-details__table js-fight-table">
 <thead class="b-fight-details__table-head_rnd"><tr class="b-fight-details__table-row">
  <th>Fighter</th><th>KD</th><th>Sig. str.</th><th>Sig. str. %</th><th>Total str.</th>
  <th>Td %</th><th>Td %</th><th>Sub. att</th><th>Rev.</th><th>Ctrl</th></tr></thead>
 {_ROUND_1}
 {_ROUND_2}
</table>
</section>
</body></html>
"""


def test_round_stats_with_tbody_round_markers():
    rounds = parse_fight_stats_rounds(_soup(FIGHT_PAGE_NEW))

    by_key = {(r.fighter_name, r.round): r.stats for r in rounds}
    assert sorted(by_key) == [
        ("Ian Machado Garry", 1), ("Ian Machado Garry", 2),
        ("Yaroslav Amosov", 1), ("Yaroslav Amosov", 2),
    ]
    assert by_key[("Ian Machado Garry", 1)]["sig_strikes_landed"] == 7
    assert by_key[("Ian Machado Garry", 2)]["knockdowns"] == 1
    assert by_key[("Yaroslav Amosov", 1)]["takedowns_landed"] == 2
    assert by_key[("Yaroslav Amosov", 1)]["submission_attempts"] == 1
    assert by_key[("Yaroslav Amosov", 1)]["control_time_seconds"] == 90


def test_guard_totals_are_the_sum_of_the_rounds_not_the_classless_table():
    # GUARD, not proof of the Issue #160 fix: parse_fight_stats already summed
    # the per-round table before it (this passes on the old code too). It pins
    # WHICH table feeds the totals: on the real page the class-less all-rounds
    # table carries the same figures, so here it is given different ones (99 of
    # 99, 8 of 9, 9:59). If the totals ever came from it, or from both tables
    # added together, this fails.
    page = (
        FIGHT_PAGE_NEW.replace("<p>12 of 37</p>", "<p>99 of 99</p>")
        .replace("<p>3 of 9</p>", "<p>8 of 9</p>")
        .replace("<p>0:10</p><p>1:30</p>", "<p>0:10</p><p>9:59</p>")
    )
    assert "99 of 99" in page and "8 of 9" in page and "9:59" in page

    totals = {t.fighter_name: t.stats for t in parse_fight_stats(_soup(page))}

    # Round 1 + round 2 of the per-round table.
    assert totals["Ian Machado Garry"]["sig_strikes_landed"] == 12
    assert totals["Ian Machado Garry"]["sig_strikes_attempted"] == 37
    assert totals["Ian Machado Garry"]["knockdowns"] == 1
    assert totals["Yaroslav Amosov"]["takedowns_landed"] == 3
    assert totals["Yaroslav Amosov"]["takedowns_attempted"] == 9
    assert totals["Yaroslav Amosov"]["control_time_seconds"] == 90
