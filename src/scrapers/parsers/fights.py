from __future__ import annotations

import re
from dataclasses import dataclass, replace
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..config import Settings
from ..models import FightStatsRecord, FightStatsRoundRecord
from ..utils import clean_text, parse_control_time_to_seconds, parse_int, parse_landed_attempted, source_id_from_url


BASE_URL = "http://ufcstats.com"


@dataclass(frozen=True)
class FightPageRecord:
    red_name: str
    blue_name: str
    red_source_id: str | None
    blue_source_id: str | None
    weight_class: str | None
    scheduled_rounds: int | None
    winner_corner: str | None
    method: str | None
    end_round: int | None
    end_time: str | None
    detail_url: str
    source_id: str
    # True when the card row carries the championship belt icon in its
    # weight-class cell (ufcstats flags title bouts with a <img src=".../belt.png">
    # there; the cell TEXT stays the clean division, e.g. "Featherweight").
    is_title_fight: bool = False


@dataclass(frozen=True)
class ParsedFightStats:
    fighter_source_id: str | None
    fighter_name: str
    stats: dict[str, int | None]


@dataclass(frozen=True)
class ParsedRoundStats:
    """One fighter's core stats for ONE round of a fight-details page (BE4)."""

    fighter_source_id: str | None
    fighter_name: str
    round: int
    stats: dict[str, int | None]


# A fight row of an event page. Until ~27-nov-2026 it carried
# data-link="http://ufcstats.com/fight-details/<id>"; since then it carries
# data-href="/fight-details/<id>" (relative). Both are read.
FIGHT_ROW_SELECTOR = "tr[data-link], tr[data-href]"


def fight_row_detail_url(row) -> str | None:
    """Absolute fight-details URL of an event-page row, in the historical
    ``http://ufcstats.com/...`` form (source_ids in the DB are derived from it).
    None for a row that does not point at a fight (it is not a card row)."""
    link = row.get("data-link") or row.get("data-href")
    if not link or "/fight-details/" not in link:
        return None
    return urljoin(BASE_URL, link)


def parse_event_fights(soup: BeautifulSoup, settings: Settings) -> list[FightPageRecord]:
    fights: list[FightPageRecord] = []
    seen: set[str] = set()
    for row in soup.select(FIGHT_ROW_SELECTOR):
        detail_url = fight_row_detail_url(row)
        if detail_url is None:
            continue
        if detail_url in seen:
            continue
        seen.add(detail_url)
        fighter_links = row.select("a[href*='/fighter-details/']")
        red_name = clean_text(fighter_links[0].get_text(" ", strip=True) if len(fighter_links) >= 1 else None) or ""
        blue_name = clean_text(fighter_links[1].get_text(" ", strip=True) if len(fighter_links) >= 2 else None) or ""
        red_source_id = source_id_from_url(fighter_links[0].get("href")) if len(fighter_links) >= 1 and fighter_links[0].get("href") else None
        blue_source_id = source_id_from_url(fighter_links[1].get("href")) if len(fighter_links) >= 2 and fighter_links[1].get("href") else None
        cells = row.select("td")
        winner_corner = _parse_winner_corner(row)
        method = _extract_dual_value(cells[7], 0) if len(cells) > 7 else None
        method_detail = _extract_dual_value(cells[7], 1) if len(cells) > 7 else None
        weight_cell = cells[6] if len(cells) > 6 else None
        fights.append(
            FightPageRecord(
                red_name=red_name,
                blue_name=blue_name,
                red_source_id=red_source_id,
                blue_source_id=blue_source_id,
                weight_class=clean_text(weight_cell.get_text(" ", strip=True) if weight_cell else None),
                scheduled_rounds=_infer_scheduled_rounds(
                    clean_text(weight_cell.get_text(" ", strip=True) if weight_cell else None),
                    is_title=_row_has_title_belt(weight_cell),
                ),
                winner_corner=winner_corner,
                method=_join_method(method, method_detail),
                end_round=parse_int(cells[8].get_text(" ", strip=True) if len(cells) > 8 else None),
                end_time=clean_text(cells[9].get_text(" ", strip=True) if len(cells) > 9 else None),
                detail_url=detail_url,
                source_id=source_id_from_url(detail_url),
                is_title_fight=_row_has_title_belt(weight_cell),
            )
        )
    return [_assign_corners(fight) for fight in fights]


def _assign_corners(fight: FightPageRecord) -> FightPageRecord:
    """Order the corners by a key that CANNOT see who won.

    ufcstats has no corner column. Its event table lists the WINNER first, so the
    "red = first fighter link" above makes red == winner on every decided bout. That
    is a straight result leak into `reach`-style features: the 232 fights of 2026
    imported through this parser came out 100% red-wins, against 44.7-52.3% in every
    other year, and it had to be repaired by hand on 2026-08-22.

    The REAL red/blue corner only exists on ufc.com (`c-listing-fight__corner-name--red`
    / `--blue`), and that is where every card imported since June 2026 gets it. For the
    historical backfill there is no such source, so corners are assigned by ascending
    fighter source_id: arbitrary, but stable and blind to the result. 8283 of the 8306
    decided pre-2026 ufcstats bouts already follow it (99.7%), and their red-win rate is
    50.3% -- exactly the balance a result-blind rule must produce.

    The two rules never fight, because `upsert_fight` refuses to overwrite a corner that
    is already stored (see repositories/fights.py): this one only ever decides brand-new
    rows. `winner_corner` is flipped with the pair so main.py keeps reading the winner
    correctly.
    """
    if not fight.red_source_id or not fight.blue_source_id:
        return fight
    if fight.red_source_id <= fight.blue_source_id:
        return fight
    mirrored = {"red": "blue", "blue": "red"}
    return replace(
        fight,
        red_name=fight.blue_name,
        blue_name=fight.red_name,
        red_source_id=fight.blue_source_id,
        blue_source_id=fight.red_source_id,
        winner_corner=mirrored.get(fight.winner_corner, fight.winner_corner),
    )


def _row_has_title_belt(weight_cell) -> bool:
    """True when a card row's weight-class cell carries the championship belt.

    ufcstats marks a title bout with an ``<img src=".../belt.png">`` in that
    cell (its text stays the plain division). Non-title bonus icons — fight.png
    (Fight of the Night), perf.png (Performance) — are deliberately NOT matched.
    """
    if weight_cell is None:
        return False
    return weight_cell.select_one("img[src*='belt']") is not None


def parse_fight_stats(soup: BeautifulSoup) -> list[ParsedFightStats]:
    """Parse per-fighter fight totals from a ufcstats fight-details page.

    ufcstats serves the stats tables broken down PER ROUND (one ``<tbody>`` row
    per round, no all-rounds totals row). The fix for the historical undercount
    (#44) is to SUM every per-round row instead of reading only round 1.

    Two tables are used, identified by their header (robust to column drift):
      - "overall" (header contains 'KD'): KD, Sig. str., Total str., Td,
        Sub. att, Ctrl.
      - "by target/position" (header contains 'Head'): Head, Body, Leg,
        Distance, Clinch, Ground. Absent on very old fights -> NULL columns.
    """
    tables = soup.select("table.b-fight-details__table")
    if not tables:
        return []
    overall = _find_stats_table(tables, "KD") or tables[0]
    targets = _find_stats_table(tables, "Head")
    overall_rows = _data_rows(overall)
    if not overall_rows:
        return []
    target_rows = _data_rows(targets) if targets is not None else []

    first_cells = overall_rows[0].find_all("td", recursive=False)
    fighter_links = first_cells[0].select("a[href*='/fighter-details/']") if first_cells else []
    fighter_names = [clean_text(link.get_text(" ", strip=True)) or "" for link in fighter_links[:2]]
    fighter_source_ids = [
        source_id_from_url(link.get("href")) if link.get("href") else None
        for link in fighter_links[:2]
    ]

    parsed: list[ParsedFightStats] = []
    for index in range(min(2, len(fighter_names))):
        sig_landed, sig_attempted = _sum_landed_attempted(overall_rows, 2, index)
        td_landed, td_attempted = _sum_landed_attempted(overall_rows, 5, index)
        head_landed, head_attempted = _sum_landed_attempted(target_rows, 3, index)
        body_landed, body_attempted = _sum_landed_attempted(target_rows, 4, index)
        leg_landed, leg_attempted = _sum_landed_attempted(target_rows, 5, index)
        distance_landed, distance_attempted = _sum_landed_attempted(target_rows, 6, index)
        clinch_landed, clinch_attempted = _sum_landed_attempted(target_rows, 7, index)
        ground_landed, ground_attempted = _sum_landed_attempted(target_rows, 8, index)
        parsed.append(
            ParsedFightStats(
                fighter_source_id=fighter_source_ids[index] if index < len(fighter_source_ids) else None,
                fighter_name=fighter_names[index],
                stats={
                    "sig_strikes_landed": sig_landed,
                    "sig_strikes_attempted": sig_attempted,
                    "takedowns_landed": td_landed,
                    "takedowns_attempted": td_attempted,
                    "submission_attempts": _sum_int(overall_rows, 7, index),
                    "control_time_seconds": _sum_seconds(overall_rows, 9, index),
                    "knockdowns": _sum_int(overall_rows, 1, index),
                    "sig_str_head_landed": head_landed,
                    "sig_str_head_attempted": head_attempted,
                    "sig_str_body_landed": body_landed,
                    "sig_str_body_attempted": body_attempted,
                    "sig_str_leg_landed": leg_landed,
                    "sig_str_leg_attempted": leg_attempted,
                    "sig_str_distance_landed": distance_landed,
                    "sig_str_distance_attempted": distance_attempted,
                    "sig_str_clinch_landed": clinch_landed,
                    "sig_str_clinch_attempted": clinch_attempted,
                    "sig_str_ground_landed": ground_landed,
                    "sig_str_ground_attempted": ground_attempted,
                },
            )
        )
    return parsed


_ROUND_MARKER_RE = re.compile(r"round\s+(\d+)", re.IGNORECASE)

# The "Round N" marker of a per-round table. Until ~27-nov-2026 a <thead> sibling
# of the data rows; since then a <tbody> of its own, each round's data row in
# the next <tbody>. Both are read.
_ROUND_MARKER_CLASS = "b-fight-details__table-row_type_head"
_ROUND_MARKER_SELECTOR = (
    f"thead.{_ROUND_MARKER_CLASS}, tbody.{_ROUND_MARKER_CLASS}"
)


def parse_fight_stats_rounds(soup: BeautifulSoup) -> list[ParsedRoundStats]:
    """Parse the PER-ROUND core stats from a ufcstats fight-details page (BE4).

    Same "overall" table (header contains 'KD') that :func:`parse_fight_stats`
    sums: one data row per round, each preceded by a "Round N" marker (a
    ``<thead>`` sibling in the old markup, a ``<tbody>`` since ~27-nov).
    The round number is read from that marker and falls back to the row's
    document position, so both markups and a marker-less variant parse. A
    table without any Round marker (an all-rounds totals table, older markup)
    is never mistaken for per-round data: rows are only accepted when at least
    one marker exists in the table.
    """
    tables = soup.select("table.b-fight-details__table")
    overall = _find_stats_table(tables, "KD") or (tables[0] if tables else None)
    if overall is None:
        return []
    markers = overall.select(_ROUND_MARKER_SELECTOR)
    if not markers:
        return []  # totals-only table: no per-round breakdown on this page
    rows = _data_rows(overall)
    parsed: list[ParsedRoundStats] = []
    for row_index, row in enumerate(rows):
        round_number = _round_number_for_row(row, row_index)
        fighter_links = _row_fighter_links(row)
        for fighter_index, link in enumerate(fighter_links[:2]):
            sig_landed, sig_attempted = parse_landed_attempted(_cell_value(row, 2, fighter_index))
            td_landed, td_attempted = parse_landed_attempted(_cell_value(row, 5, fighter_index))
            parsed.append(
                ParsedRoundStats(
                    fighter_source_id=source_id_from_url(link.get("href")) if link.get("href") else None,
                    fighter_name=clean_text(link.get_text(" ", strip=True)) or "",
                    round=round_number,
                    stats={
                        "sig_strikes_landed": sig_landed,
                        "sig_strikes_attempted": sig_attempted,
                        "takedowns_landed": td_landed,
                        "takedowns_attempted": td_attempted,
                        "submission_attempts": parse_int(_cell_value(row, 7, fighter_index)),
                        "control_time_seconds": parse_control_time_to_seconds(_cell_value(row, 9, fighter_index)),
                        "knockdowns": parse_int(_cell_value(row, 1, fighter_index)),
                    },
                )
            )
    return parsed


def _row_fighter_links(row) -> list:
    first_cells = row.find_all("td", recursive=False)
    if not first_cells:
        return []
    return first_cells[0].select("a[href*='/fighter-details/']")


def _round_number_for_row(row, row_index: int) -> int:
    """Round of a per-round data row: nearest preceding "Round N" marker.

    The per-round table interleaves ``<thead class="...__table-row_type_head">
    <th>Round N</th></thead>`` with the data rows inside one tbody (old markup),
    or puts each round's row in its own ``<tbody>`` right after a
    ``<tbody class="...__table-row_type_head">`` marker (since ~27-nov-2026).
    Falls back to the row's 1-based document position when no marker precedes it.
    """
    marker = row.find_previous_sibling("thead")
    if marker is None and row.parent is not None and row.parent.name == "tbody":
        # Since ~27-nov-2026: <tbody class="..._type_head">Round N</tbody><tbody><tr>
        marker = row.parent.find_previous_sibling("tbody", class_=_ROUND_MARKER_CLASS)
    if marker is not None:
        match = _ROUND_MARKER_RE.search(marker.get_text(" ", strip=True))
        if match:
            return int(match.group(1))
    return row_index + 1


def build_fight_stats_round_record(
    fight_id: int, fighter_id: int, parsed: ParsedRoundStats
) -> FightStatsRoundRecord:
    stats = parsed.stats
    return FightStatsRoundRecord(
        fight_id=fight_id,
        fighter_id=fighter_id,
        round=parsed.round,
        sig_strikes_landed=stats["sig_strikes_landed"],
        sig_strikes_attempted=stats["sig_strikes_attempted"],
        takedowns_landed=stats["takedowns_landed"],
        takedowns_attempted=stats["takedowns_attempted"],
        submission_attempts=stats["submission_attempts"],
        control_time_seconds=stats["control_time_seconds"],
        knockdowns=stats["knockdowns"],
    )


def build_fight_stats_record(fight_id: int, fighter_id: int, parsed: ParsedFightStats) -> FightStatsRecord:
    stats = parsed.stats
    return FightStatsRecord(
        fight_id=fight_id,
        fighter_id=fighter_id,
        sig_strikes_landed=stats["sig_strikes_landed"],
        sig_strikes_attempted=stats["sig_strikes_attempted"],
        takedowns_landed=stats["takedowns_landed"],
        takedowns_attempted=stats["takedowns_attempted"],
        submission_attempts=stats["submission_attempts"],
        control_time_seconds=stats["control_time_seconds"],
        knockdowns=stats["knockdowns"],
        sig_str_head_landed=stats["sig_str_head_landed"],
        sig_str_head_attempted=stats["sig_str_head_attempted"],
        sig_str_body_landed=stats["sig_str_body_landed"],
        sig_str_body_attempted=stats["sig_str_body_attempted"],
        sig_str_leg_landed=stats["sig_str_leg_landed"],
        sig_str_leg_attempted=stats["sig_str_leg_attempted"],
        sig_str_distance_landed=stats["sig_str_distance_landed"],
        sig_str_distance_attempted=stats["sig_str_distance_attempted"],
        sig_str_clinch_landed=stats["sig_str_clinch_landed"],
        sig_str_clinch_attempted=stats["sig_str_clinch_attempted"],
        sig_str_ground_landed=stats["sig_str_ground_landed"],
        sig_str_ground_attempted=stats["sig_str_ground_attempted"],
    )


def _parse_winner_corner(row: BeautifulSoup) -> str | None:
    first_cell = row.select_one("td")
    if not first_cell:
        return None
    values = [value.lower() for value in _extract_column_values(first_cell)]
    if len(values) >= 2:
        red_result = values[0]
        blue_result = values[1]
        if red_result == "w" and blue_result == "l":
            return "red"
        if red_result == "l" and blue_result == "w":
            return "blue"
        if {red_result, blue_result} & {"d", "draw", "nc"}:
            return None
    text = clean_text(first_cell.get_text(" ", strip=True) if first_cell else None)
    if not text:
        return None
    normalized = [value.lower() for value in text.split() if value]
    if normalized[:2] == ["w", "l"]:
        return "red"
    if normalized[:2] == ["l", "w"]:
        return "blue"
    if any(value in {"d", "draw", "nc"} for value in normalized):
        return None
    return None


def _extract_column_values(cell: BeautifulSoup) -> list[str]:
    values = [clean_text(node.get_text(" ", strip=True)) for node in cell.select("p")]
    return [value for value in values if value]


def _find_stats_table(tables, header_keyword: str):
    """Return the first stats table whose header contains ``header_keyword``.

    Robust to ufcstats serving either per-round-only tables (current) or a
    separate all-rounds totals table first (older markup): the first match wins,
    and summing 1 totals row or N round rows both yield the fight total.
    """
    keyword = header_keyword.lower()
    for table in tables:
        head = table.find("thead")
        if not head:
            continue
        header_text = " ".join(th.get_text(" ", strip=True) for th in head.find_all("th")).lower()
        if keyword in header_text:
            return table
    return None


def _data_rows(table) -> list:
    """Per-round data rows of a stats table (rows that carry fighter links)."""
    if table is None:
        return []
    rows = []
    for row in table.select("tbody tr"):
        if row.find_all("td", recursive=False) and row.select_one("a[href*='/fighter-details/']"):
            rows.append(row)
    return rows


def _cell_value(row, col_index: int, fighter_index: int) -> str | None:
    cells = row.find_all("td", recursive=False)
    if col_index >= len(cells):
        return None
    paragraphs = cells[col_index].select("p")
    if fighter_index >= len(paragraphs):
        return None
    return paragraphs[fighter_index].get_text(" ", strip=True)


def _sum_landed_attempted(rows, col_index: int, fighter_index: int) -> tuple[int | None, int | None]:
    landed_total = 0
    attempted_total = 0
    seen = False
    for row in rows:
        landed, attempted = parse_landed_attempted(_cell_value(row, col_index, fighter_index))
        if landed is not None and attempted is not None:
            landed_total += landed
            attempted_total += attempted
            seen = True
    return (landed_total, attempted_total) if seen else (None, None)


def _sum_int(rows, col_index: int, fighter_index: int) -> int | None:
    total = 0
    seen = False
    for row in rows:
        value = parse_int(_cell_value(row, col_index, fighter_index))
        if value is not None:
            total += value
            seen = True
    return total if seen else None


def _sum_seconds(rows, col_index: int, fighter_index: int) -> int | None:
    total = 0
    seen = False
    for row in rows:
        value = parse_control_time_to_seconds(_cell_value(row, col_index, fighter_index))
        if value is not None:
            total += value
            seen = True
    return total if seen else None


def _extract_dual_value(cell: BeautifulSoup, index: int) -> str | None:
    values = _extract_column_values(cell)
    if index >= len(values):
        return None
    return values[index]


def _join_method(method: str | None, detail: str | None) -> str | None:
    if method and detail:
        return f"{method} - {detail}"
    return method or detail


def _infer_scheduled_rounds(weight_class: str | None, *, is_title: bool = False) -> int | None:
    """GUESS of the rounds from an event-page row: 5 for a title bout, else 3.

    ufcstats marks a title bout with a belt ICON in this cell, never with text,
    so the text test alone wrote 3 for every title fight ever imported (479 of
    them on 6-dic-2026) [n-6]. Still a guess both ways: ufcstats also puts the
    belt on 3-round TOURNAMENT finals (TUF, Road to UFC: 30+ of them went to a
    R3 5:00 decision), and it cannot see a non-title 5-round main or co-main.
    Callers holding the fight-details page must prefer
    :func:`scheduled_rounds_from_detail`.
    """
    if not weight_class:
        return None
    if is_title:
        return 5
    lowered = weight_class.lower()
    if "title" in lowered or "main event" in lowered:
        return 5
    return 3


_TIME_FORMAT_ROUNDS_RE = re.compile(r"(\d+)\s*rnd", re.IGNORECASE)


def parse_scheduled_rounds(soup: BeautifulSoup) -> int | None:
    """Scheduled rounds from a fight-details page's "Time format:" item.

    The event page only allows INFERRING the rounds from the weight-class cell
    (:func:`_infer_scheduled_rounds`: 3 unless the text says title/main event),
    which is wrong for non-title 5-round main events — e.g. a Fight Night
    headliner whose cell just says "Middleweight Bout". The fight's own detail
    page states the truth ("Time format: 5 Rnd (5-5-5-5-5)"), so callers that
    already fetch it should prefer this value. None when the item is missing
    or carries no round count (e.g. "No Time Limit").
    """
    for item in soup.select("i.b-fight-details__text-item, i.b-fight-details__text-item_first"):
        label = item.select_one("i.b-fight-details__label")
        if label is None:
            continue
        if "time format" not in (label.get_text(" ", strip=True) or "").lower():
            continue
        match = _TIME_FORMAT_ROUNDS_RE.search(item.get_text(" ", strip=True))
        return int(match.group(1)) if match else None
    return None

def parse_bout_label(soup: BeautifulSoup) -> str | None:
    """UFCStats' own label for the bout, verbatim [b-rotulo-titulo].

    The fight-details page heads each bout with it: "Light Heavyweight Bout",
    "UFC Heavyweight Title Bout", "Ultimate Fighter 33 Welterweight Tournament
    Title Bout", "Road to UFC Season 4 Flyweight Tournament Title Bout". The
    belt / bonus icons sit inside the same element as <img> (no text), so the
    text alone is the label. Whitespace is collapsed; None when the head is
    missing or carries no text (never an empty string).
    """
    el = soup.select_one("i.b-fight-details__fight-title")
    if el is None:
        return None
    text = " ".join(el.get_text(" ", strip=True).split())
    return text or None


def is_title_label(label: str | None) -> bool | None:
    """Whether a UFCStats bout label is a title bout; None if there is no label.

    "Title Bout" covers the UFC belts (interim included) AND the tournament
    finals (TUF, Road to UFC) — the same scope as the belt icon and as ufc.com's
    "... Title Bout" class text, so is_title_fight keeps one meaning. Telling a
    UFC belt from a tournament final is the label's job (fights.bout_label),
    not this flag's.

    The BMF is NOT a title here: UFCStats labels it "UFC BMF Title Bout" (and
    gives it the belt icon), but the 4 BMF bouts already stored are
    is_title_fight = false and none of the 481 ufcstats titles is a BMF, so
    counting it would give the flag two meanings by date (the web's belt and
    the model read it). Pending the owner's call; the literal label is kept in
    fights.bout_label either way.
    """
    if label is None:
        return None
    lowered = label.lower()
    if "bmf" in lowered.split():
        return False
    return "title bout" in lowered


def is_ufc_belt_label(label: str | None) -> bool:
    """Whether a UFCStats label may RAISE fights.is_title_fight [e-title-fix].

    Only a UFC belt (interim included): is_title_label minus the tournament
    finals (TUF, Road to UFC, the pre-2001 one-night tournaments), which the
    owner ruled are not belts [d-titulo, b-pre2001]. The BMF is already out.

    Same rule as the web's cinturonPorRotuloSql (cinturon-ufc.ts):
    ``ILIKE 'UFC %Title Bout'`` and neither "tournament" nor "bmf" anywhere,
    so another promotion's belt ("Strikeforce ... Title Bout") never counts.
    """
    if label is None:
        return False
    lowered = label.lower()
    return (
        lowered.startswith("ufc ")
        and lowered.endswith("title bout")
        and "tournament" not in lowered
        and "bmf" not in lowered
    )


def scheduled_rounds_from_detail(soup: BeautifulSoup, fallback: int | None) -> int | None:
    """The rounds to store for a bout whose fight-details page is in hand.

    The page's own "Time format" is the truth; the event-page guess
    (``FightPageRecord.scheduled_rounds``) only stands when the page carries
    no round count. Shared by every importer that already fetches the page,
    so none of them pays an extra request for it.
    """
    return parse_scheduled_rounds(soup) or fallback
