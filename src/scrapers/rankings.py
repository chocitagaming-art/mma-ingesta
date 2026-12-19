"""Scrape the official UFC rankings (pound-for-pound + per-division top 15 + champions)
and load them into the `rankings` table.

Two tables, each read by its NAME [R1]
--------------------------------------
Since December 2026 ufc.com/rankings carries two blocks:
  - «All Rankings»: the media-panel ranking (13 divisions with the two P4P).
    It goes to `rankings`, as it always did, and it is what the whole project
    reads (champion, fighter page, prediction model...).
  - «All Meta Rankings»: ufc.com's math-model ranking, shown by default
    (11 divisions, no P4P). It goes to its own table, `rankings_meta`
    (migration 040), and nothing else reads it.
Each block is found by its heading, never by "the one with more rows": the old
parser took the 24 groupings for desktop + mobile duplicates and kept the
richer one per division, so a Meta table one row longer would have replaced
the media ranking without anyone noticing (the "Lopes nº1 lightweight" rumour
was the Meta table).

A run whose content equals the last snapshot of the same table writes nothing
("sin cambios"): the alarm clock runs this cron several times a week.

Each table also keeps its tab's footer, ufc.com's own date («Last updated:
Tuesday, Dec. 08»): rankings_meta.ufc_updated_text (040) and, for the media
table, rankings.ufc_updated_text (041, dat-5). The web shows that date, not the
day we collected it. See _media_unchanged for how it enters «sin cambios».

Source note
-----------
We read the English ufc.com/rankings page, which is server-rendered HTML (no JS
needed). ufcespanol.com publishes the identical ranking, but with SPANISH
division headers that DIVISION_SLUGS does not map, so it is deliberately NOT a
source (see RANKINGS_SOURCES).

We do not reuse `UfcStatsClient` from http.py because its anti-bot solver is specific to
ufcstats.com's SHA challenge; ufc.com just needs the bot's identity + a warm
session. We keep the same good-citizen rate limiting via `Settings.request_delay_seconds`.

Name matching against the `fighters` table reuses espn.py's logic
(exact -> normalized -> fuzzy @ 0.92).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from difflib import get_close_matches

import requests
from bs4 import BeautifulSoup

from .config import Settings, get_settings
from .db import connect
from .espn import (
    FUZZY_MATCH_THRESHOLD,
    _build_exact_name_index,
    _build_normalized_name_index,
    _match_fighter,
    _normalize_name,
)
from .identity import BOT_USER_AGENT
from .logging_config import configure_logging
from .matching import fold as _fold, ratio
from .repositories.fighters import get_all_fighters
from .rankings_correcciones import aplicar_correcciones
from .repositories.rankings import (
    RankingRecord,
    delete_rankings_for_snapshot,
    ensure_ufc_promotion,
    get_ufc_promotion_id,
    insert_ranking,
    latest_rankings_snapshot,
    rankings_have_updated_text,
)
from .repositories.rankings_meta import (
    META_COLUMNS,  # noqa: F401  (re-exported for the migration test)
    MetaTableMissing,
    delete_rankings_meta_for_snapshot,
    insert_ranking_meta,
    latest_rankings_meta_snapshot,
)


LOGGER = logging.getLogger(__name__)

# (home_url, rankings_url) candidates, tried in order. The home is fetched first to
# warm the session cookies.
# 🪤 ufcespanol.com used to sit FIRST here, "in case it ever becomes reachable":
# it 403'd the Chrome User-Agent but answers 200 to the honest bot (measured
# 6-dic-2026), and its headers are Spanish ("Peso mosca", "Ligero"): parsed
# live it gave 3 divisions and 20 unmapped ones, and the run would have
# replaced the day's snapshot with those 3. Out until the parser maps Spanish.
RANKINGS_SOURCES: list[tuple[str, str]] = [
    ("https://www.ufc.com/", "https://www.ufc.com/rankings"),
]

# Headers for every ufc.com HTML page the ingest reads (rankings, events,
# weigh-ins, posters, the Wayback backfill). The owner's rule [d-ua]: the
# project's bot identity and nothing pretending to be a browser — no Chrome UA,
# no sec-ch-ua / Sec-Fetch client hints. Accept/Accept-Language are plain
# content negotiation. Measured 6-dic-2026: ufc.com answers 200 to all of it.
PAGE_HEADERS = {
    "User-Agent": BOT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en-US;q=0.8,en;q=0.7",
}

# Sentinel stored in rank_change for fighters that (re-)entered the ranking ("NR"/NEW).
RANK_CHANGE_NEW = 999

# Scraped display name (normalized) -> canonical name in the fighters table, for cases
# where ufc.com embeds a nickname in the official name. Used only to resolve fighter_id;
# the contract's fighter_name column always stores the scraped name verbatim.
NAME_ALIASES: dict[str, str] = {
    "michael venom page": "Michael Page",
}

# Canonical division slugs (the data contract the frontend reads). Keyed by the
# cleaned, lowercased division header from ufc.com.
DIVISION_SLUGS: dict[str, str] = {
    "men's pound-for-pound": "mens_pound_for_pound",
    "women's pound-for-pound": "womens_pound_for_pound",
    "flyweight": "flyweight",
    "bantamweight": "bantamweight",
    "featherweight": "featherweight",
    "lightweight": "lightweight",
    "welterweight": "welterweight",
    "middleweight": "middleweight",
    "light heavyweight": "light_heavyweight",
    "heavyweight": "heavyweight",
    "women's strawweight": "womens_strawweight",
    "women's flyweight": "womens_flyweight",
    "women's bantamweight": "womens_bantamweight",
}

P4P_SLUGS = {"mens_pound_for_pound", "womens_pound_for_pound"}

# THE GUARD [b-guarda-rankings]. A normal page gives the 13 divisions above.
# A run DELETES the day's snapshot and writes the new one, so a half-broken
# source (ufcespanol.com parsed live on 6-dic-2026: 3 mapped divisions, 20
# unmapped headers) would leave the site with 3 divisions until next week.
# Below MIN_DIVISIONS, or with ANY unmapped header (the page changed under the
# parser), nothing is deleted or written: WARNING, `guarda_rankings` in the
# summary and a non-zero exit, so the Wednesday cron goes red and warns.
# 12, not 13: one division missing for a week (e.g. ufc.com briefly drops a
# women's table) is better published than a stale snapshot; the owner's call.
MIN_DIVISIONS = 12
# [codex-c7] Divisions alone are not enough: the 13 headers with cropped tables
# (1 or 0 fighters each) used to pass and replace a good snapshot with 11-24
# rows. A normal page parses 13 * 15 ranked + 11 champions = 206 rows. The
# guard also asks for:
#   - MIN_TOTAL_ROWS parsed rows (ranked + champions). One division missing,
#     the owner's rule above, still gives 12 * 15 + 10 = 190;
#   - at least MIN_FULL_MENS_DIVISIONS of the 8 MEN'S weight divisions with
#     MIN_RANKED_PER_DIVISION fighters or more. 7 of 8 leaves room for the one
#     missing division. Only the men's: they are deep and always list 15, so
#     a short one means a cropped table. The women's rosters are thin and a
#     real page may list fewer (I1: no Heavyweight + Women's Bantamweight
#     with 9 = 184 rows, a real-looking page, used to be blocked);
#   - a floor for EVERY weight division (men's and women's): fewer than
#     MIN_RANKED_FLOOR ranked counts as a broken table. Broken tables plus
#     missing divisions may add up to the owner's one-division allowance and
#     no more (two women's tables cut to 5 still reach 186 rows). 8, not 10:
#     a real women's table with 9 (Codex I1) is published.
MIN_TOTAL_ROWS = 180
MIN_RANKED_FLOOR = 8
MIN_RANKED_PER_DIVISION = 10
MENS_WEIGHT_SLUGS = {
    "flyweight", "bantamweight", "featherweight", "lightweight",
    "welterweight", "middleweight", "light_heavyweight", "heavyweight",
}
MIN_FULL_MENS_DIVISIONS = 7

# [R1] The heading of each block on ufc.com/rankings (measured 15-dic-2026).
MEDIA_BLOCK_TITLE = "All Rankings"
META_BLOCK_TITLE = "All Meta Rankings"

# The Meta table: the 11 weight divisions, no P4P. Same guard as the media
# one, scaled: one division missing is still published (10), and the rows a
# normal page gives (11 * 15 + 11 champions = 176) with the same margin the
# media guard has (one division missing plus a women's table at 9 = 154).
META_DIVISION_SLUGS = frozenset(set(DIVISION_SLUGS.values()) - P4P_SLUGS)
MIN_META_DIVISIONS = 10
MIN_META_TOTAL_ROWS = 150


@dataclass
class RankedEntry:
    rank_position: int
    fighter_name: str
    rank_change: int | None


@dataclass
class ParsedDivision:
    slug: str
    champion_name: str | None
    entries: list[RankedEntry] = field(default_factory=list)


# --------------------------------------------------------------------------- fetch


def _fetch_rankings_html(settings: Settings) -> tuple[str, str]:
    session = requests.Session()
    session.headers.update(PAGE_HEADERS)
    last_error: Exception | None = None
    for home_url, rankings_url in RANKINGS_SOURCES:
        try:
            session.get(home_url, timeout=settings.request_timeout_seconds)
            time.sleep(settings.request_delay_seconds)
            response = session.get(rankings_url, timeout=settings.request_timeout_seconds)
            response.encoding = "utf-8"
            if response.status_code == 200 and "view-grouping" in response.text:
                LOGGER.info("Fetched UFC rankings from %s", rankings_url)
                return response.text, rankings_url
            LOGGER.warning(
                "Source %s unusable (status=%s, has_markup=%s)",
                rankings_url,
                response.status_code,
                "view-grouping" in response.text,
            )
        except requests.RequestException as exc:
            last_error = exc
            LOGGER.warning("Failed to fetch %s: %s", rankings_url, exc)
        time.sleep(settings.request_delay_seconds)
    raise RuntimeError(
        f"Could not fetch UFC rankings from any source. Last error: {last_error}"
    )


# --------------------------------------------------------------------------- parse


def _clean_header(header_el) -> str:
    # The header is e.g. "Men's Pound-for-Pound<span>Top Rank</span>"; drop the span.
    el = BeautifulSoup(str(header_el), "lxml")
    for span in el.select("span"):
        span.extract()
    text = el.get_text(" ", strip=True)
    return _normalize_header_text(text)


def _normalize_header_text(text: str) -> str:
    text = text.replace("’", "'")  # curly -> straight apostrophe
    text = re.sub(r"\btop rank\b", "", text, flags=re.IGNORECASE)
    return " ".join(text.split()).lower()


def _header_to_slug(cleaned_header: str) -> str | None:
    return DIVISION_SLUGS.get(cleaned_header)


def _parse_rank_change(cell) -> int | None:
    if cell is None:
        return None
    text = cell.get_text(" ", strip=True)
    if not text:
        return None
    classes = " ".join(
        span_class
        for span in cell.select("span")
        for span_class in span.get("class", [])
    )
    number_match = re.search(r"(\d+)", text)
    number = int(number_match.group(1)) if number_match else None
    if "rank-increase" in classes:
        return number
    if "rank-decrease" in classes:
        return -number if number is not None else None
    if "not-ranked" in classes or text.upper() == "NR":
        return RANK_CHANGE_NEW
    return None


def _normalize_title(text: str) -> str:
    return " ".join(text.replace("’", "'").split()).casefold()


def _find_titled_block(soup: BeautifulSoup, title: str):
    """The block whose heading is exactly `title` (its parent element), or None."""
    wanted = _normalize_title(title)
    for heading in soup.find_all(["h2", "h3"]):
        if _normalize_title(heading.get_text(" ", strip=True)) == wanted:
            return heading.parent
    return None


# Rank cells: the media table uses views-field-weight-class-rank[-change], the
# Meta one views-field-meta-weight-class-rank[-change].
RANK_CELL_SELECTOR = "td.views-field-weight-class-rank, td.views-field-meta-weight-class-rank"
RANK_CHANGE_CELL_SELECTOR = (
    "td.views-field-weight-class-rank-change, td.views-field-meta-weight-class-rank-change"
)


# Which table a grouping belongs to is told by THREE independent signals, so a
# rename on ufc.com of any one of them never lets one table into the other
# (Codex, 15-dic: with both tabs under one parent, the cell class alone was
# the only thing keeping the Meta table out of `rankings`):
#   1. its cells (views-field-meta-weight-class-rank vs views-field-weight-class-rank);
#   2. the Drupal view it sits in (view-display-id-meta_rankings);
#   3. the titled heading it comes after in the document.
# A grouping is read for one table only if NO signal points at the other one;
# the Meta table also needs at least one signal pointing at it.


def _heading_before(grouping) -> str | None:
    """The table title («All Rankings» / «All Meta Rankings») of the nearest
    titled heading before the grouping, in document order, or None."""
    titles = {_normalize_title(MEDIA_BLOCK_TITLE), _normalize_title(META_BLOCK_TITLE)}
    heading = grouping.find_previous(
        lambda tag: tag.name in ("h2", "h3")
        and _normalize_title(tag.get_text(" ", strip=True)) in titles
    )
    return None if heading is None else _normalize_title(heading.get_text(" ", strip=True))


def _is_meta_grouping(grouping, meta_block) -> bool:
    """Any signal says Meta."""
    if meta_block is not None and any(parent is meta_block for parent in grouping.parents):
        return True
    return (
        grouping.select_one("td.views-field-meta-weight-class-rank") is not None
        or grouping.find_parent(class_="view-display-id-meta_rankings") is not None
        or _heading_before(grouping) == _normalize_title(META_BLOCK_TITLE)
    )


def _is_media_grouping(grouping) -> bool:
    """Any signal says media: media cells (and no Meta ones), or it comes after
    the «All Rankings» heading."""
    return (
        grouping.select_one("td.views-field-weight-class-rank") is not None
        and grouping.select_one("td.views-field-meta-weight-class-rank") is None
    ) or _heading_before(grouping) == _normalize_title(MEDIA_BLOCK_TITLE)


def _parse_rankings(
    html: str, counts: Counter, *, allow_untitled: bool = False
) -> list[ParsedDivision]:
    """The MEDIA ranking: the groupings under the «All Rankings» heading only.

    No heading -> nothing (counts["media_block_missing"]), so the guard trips
    and the cron goes red instead of guessing which block is which.
    `allow_untitled` is for rankings_backfill: Wayback pages from before the
    Meta table have no heading; it reads the whole page, still skipping any
    Meta grouping.
    """
    soup = BeautifulSoup(html, "lxml")
    block = _find_titled_block(soup, MEDIA_BLOCK_TITLE)
    if block is not None:
        # The heading's parent may also hold the Meta tab (both tabs in one
        # wrapper): its groupings are told apart by cells, view and heading
        # (see _is_meta_grouping), so «the one with more rows» can never pick
        # the Meta table.
        groupings = [
            g for g in block.select("div.view-grouping") if not _is_meta_grouping(g, None)
        ]
    elif allow_untitled:
        meta_block = _find_titled_block(soup, META_BLOCK_TITLE)
        groupings = [
            g for g in soup.select("div.view-grouping") if not _is_meta_grouping(g, meta_block)
        ]
    else:
        counts["media_block_missing"] += 1
        LOGGER.warning(
            "No %r block on the page: the media ranking is not read.", MEDIA_BLOCK_TITLE
        )
        return []
    return _parse_groupings(groupings, counts)


def _parse_meta_rankings(html: str, counts: Counter) -> list[ParsedDivision]:
    """The META ranking: the groupings under «All Meta Rankings» only.

    No heading -> [] and counts["block_missing"].
    """
    soup = BeautifulSoup(html, "lxml")
    block = _find_titled_block(soup, META_BLOCK_TITLE)
    if block is None:
        counts["block_missing"] += 1
        return []
    # A grouping enters only with a POSITIVE Meta signal (cells, view or the
    # «All Meta Rankings» heading before it) and no media one: "no media signal"
    # alone let the media tab in when ufc.com renamed both the «All Rankings»
    # title and the media cells in a shared wrapper (Codex, 15-dic, 2nd round).
    groupings = [
        g for g in block.select("div.view-grouping")
        if _is_meta_grouping(g, None) and not _is_media_grouping(g)
    ]
    # The Meta table has no P4P: one showing up here is not a Meta division.
    return [d for d in _parse_groupings(groupings, counts) if d.slug not in P4P_SLUGS]


def _parse_updated_text(html: str, which: str) -> str | None:
    """The footer of a tab, e.g. "Last updated: Saturday, Dec. 12" (which =
    "media" or "meta"), or None if the page has none."""
    soup = BeautifulSoup(html, "lxml")
    paragraph = soup.select_one(f"p.list-denotions__updated--{which}")
    if paragraph is None:
        return None
    text = " ".join(paragraph.get_text(" ", strip=True).split())
    return text or None


def _parse_groupings(groupings, counts: Counter) -> list[ParsedDivision]:
    # One division per slug. The "TWICE (desktop + mobile)" this used to blame
    # was most likely the second block; each block is read on its own now, but
    # collapsing a repeated slug INSIDE one block stays as a defence: duplicate
    # (slug, rank_position) rows were the root cause of the doubled 2026-06-24
    # snapshot. The richer grouping is kept, so the load stays a clean 13
    # divisions / ~206 rows.
    by_slug: dict[str, ParsedDivision] = {}
    for grouping in groupings:
        header_el = grouping.select_one("div.view-grouping-header")
        if header_el is None:
            continue
        cleaned = _clean_header(header_el)
        slug = _header_to_slug(cleaned)
        if slug is None:
            counts["unmapped_divisions"] += 1
            LOGGER.warning("Unmapped division header: %r (cleaned=%r)", header_el.get_text(strip=True), cleaned)
            continue

        champion_name: str | None = None
        if slug not in P4P_SLUGS:
            champion_link = grouping.select_one(".rankings--athlete--champion .info h5 a") or \
                grouping.select_one(".rankings--athlete--champion .info h5")
            if champion_link is not None:
                champion_name = champion_link.get_text(strip=True) or None
            if champion_name is None:
                LOGGER.warning("No champion found for division %s", slug)

        entries: list[RankedEntry] = []
        for row in grouping.select("table tbody tr"):
            name_cell = row.select_one("td.views-field-title")
            if name_cell is None:
                continue
            name = name_cell.get_text(strip=True)
            if not name:
                continue
            change_cell = row.select_one(RANK_CHANGE_CELL_SELECTOR)
            # Rank is derived from DOM row order, which is authoritative. The page's
            # printed number is unreliable (ufc.com has duplicated e.g. "6" twice and
            # skipped "7" in some women's divisions); we only use it to flag mismatches.
            position = len(entries) + 1
            rank_cell = row.select_one(RANK_CELL_SELECTOR)
            page_rank = rank_cell.get_text(strip=True) if rank_cell else ""
            if page_rank.isdigit() and int(page_rank) != position:
                counts["rank_mismatches"] += 1
                LOGGER.warning(
                    "Division %s: page rank %s != row position %s for %r; using row position",
                    slug, page_rank, position, name,
                )
            entries.append(
                RankedEntry(
                    rank_position=position,
                    fighter_name=name,
                    rank_change=_parse_rank_change(change_cell),
                )
            )

        parsed = ParsedDivision(slug=slug, champion_name=champion_name, entries=entries)
        existing = by_slug.get(slug)
        if existing is None:
            by_slug[slug] = parsed
        else:
            # Duplicate render of the same division: keep the richer block (more
            # ranked entries), but carry over a champion from whichever block has one
            # so an asymmetric/partial render can never drop rank 0. Reassigning an
            # existing dict key keeps the original first-seen ordering.
            counts["duplicate_groupings"] += 1
            kept = parsed if len(parsed.entries) > len(existing.entries) else existing
            kept.champion_name = kept.champion_name or existing.champion_name or parsed.champion_name
            by_slug[slug] = kept
            LOGGER.info(
                "Collapsed duplicate grouping for division %s (kept %d entries)",
                slug, len(kept.entries),
            )
    return list(by_slug.values())


# --------------------------------------------------------------------------- build + load


def _build_folded_index(fighters) -> dict[str, object]:
    """Map diacritic-folded name -> fighter. Folded keys that map to more than one
    distinct fighter (e.g. 'Jung-Yeob Lee' vs 'Jung Yeob Lee' both fold to the same
    key) are dropped as ambiguous, so the name simply falls through to fighter_id NULL
    (which the contract allows) instead of being steered to the wrong record."""
    index: dict[str, object] = {}
    ambiguous: set[str] = set()
    for fighter in fighters:
        if not fighter.name:
            continue
        key = _fold(fighter.name)
        existing = index.get(key)
        if existing is not None and existing.id != fighter.id:
            ambiguous.add(key)
        else:
            index[key] = fighter
    for key in ambiguous:
        index.pop(key, None)
    return index


def _match_fighter_folded(name: str, folded_index: dict[str, object]):
    """Secondary, diacritic-insensitive match used only when espn matching fails.
    Prefers an exact folded-key hit; the fuzzy fallback is guarded (same token count
    and same first name) to avoid attaching a wrong fighter_id to someone who is
    genuinely absent from the DB."""
    key = _fold(name)
    if not key:
        return None
    direct = folded_index.get(key)
    if direct is not None:
        return direct
    candidates = get_close_matches(key, folded_index.keys(), n=1, cutoff=FUZZY_MATCH_THRESHOLD)
    if not candidates:
        return None
    candidate = candidates[0]
    if ratio(key, candidate) < FUZZY_MATCH_THRESHOLD:
        return None
    key_tokens = key.split()
    candidate_tokens = candidate.split()
    if len(key_tokens) != len(candidate_tokens) or key_tokens[0] != candidate_tokens[0]:
        return None
    return folded_index[candidate]


def _assert_no_duplicate_rank_slots(records: list[RankingRecord]) -> None:
    """Fail clearly if two records share a (division, rank_position) slot.

    insert_ranking upserts on (fighter_id, promotion, division, snapshot) — a
    DIFFERENT key from the slot UNIQUE of migration 007 (promotion, division,
    rank_position, snapshot). So two entries with the same rank_position but
    different fighters slip past the ON CONFLICT and hit the slot UNIQUE as a raw
    IntegrityError mid-loop, aborting the whole snapshot. Catching it here turns
    that into a readable error naming the division and slot, BEFORE any write.
    """
    seen: dict[tuple[str, int], str] = {}
    for record in records:
        slot = (record.division, record.rank_position)
        if slot in seen:
            raise ValueError(
                f"Duplicate ranking slot in division {record.division!r} at "
                f"rank_position {record.rank_position}: {seen[slot]!r} and "
                f"{record.fighter_name!r} — the parser emitted two fighters for "
                "the same slot in one snapshot."
            )
        seen[slot] = record.fighter_name


def _build_records(
    divisions: list[ParsedDivision],
    promotion_id: int,
    snapshot_date: date,
    fighters,
    counts: Counter,
) -> list[RankingRecord]:
    exact_index = _build_exact_name_index(fighters)
    normalized_index = _build_normalized_name_index(fighters)
    folded_index = _build_folded_index(fighters)
    records: list[RankingRecord] = []

    def make_record(name: str, rank_position: int, is_champion: bool, rank_change: int | None) -> RankingRecord:
        lookup = NAME_ALIASES.get(_normalize_name(name), name)
        match = _match_fighter(lookup, exact_index, normalized_index)
        if match is None:
            match = _match_fighter_folded(lookup, folded_index)
            if match is not None:
                counts["matched_folded"] += 1
        if match is None:
            counts["unmatched"] += 1
            LOGGER.info("No fighter match for %r", name)
        else:
            counts["matched"] += 1
        return RankingRecord(
            fighter_id=match.id if match else None,
            promotion_id=promotion_id,
            division=slug,
            rank_position=rank_position,
            snapshot_date=snapshot_date,
            is_champion=is_champion,
            fighter_name=name,
            rank_change=rank_change,
        )

    for division in divisions:
        slug = division.slug
        if division.champion_name:
            records.append(make_record(division.champion_name, 0, True, None))
            counts["champions"] += 1
        for entry in division.entries:
            records.append(make_record(entry.fighter_name, entry.rank_position, False, entry.rank_change))
            counts["ranked"] += 1
        counts["divisions"] += 1
    # Manual corrections for the cases where ufc.com itself lags behind reality (a
    # vacated title it has not published yet). Each one carries its own guard and
    # expiry and retires itself once the source catches up — see
    # rankings_correcciones.py. Applied AFTER building and BEFORE the slot guard, so
    # what we validate is exactly what we are about to write.
    records = aplicar_correcciones(records, hoy=snapshot_date, counts=counts)
    # Guard the slot UNIQUE before any delete/insert: a readable error beats a
    # raw IntegrityError mid-loop that would abort the whole snapshot.
    _assert_no_duplicate_rank_slots(records)
    return records


def _guard_trips(
    divisions: list[ParsedDivision],
    counts: Counter,
    *,
    expected_slugs: set[str] | frozenset[str],
    min_divisions: int,
    min_rows: int,
) -> bool:
    """THE GUARD for one table (see MIN_DIVISIONS): True = do not write it.

    Fills divisions_parsed, rows_parsed, full_mens_divisions and
    thin_weight_divisions in `counts`.
    """
    counts["divisions_parsed"] = len(divisions)
    counts["rows_parsed"] = sum(
        len(d.entries) + (1 if d.champion_name else 0) for d in divisions
    )
    counts["full_mens_divisions"] = sum(
        1 for d in divisions
        if d.slug in MENS_WEIGHT_SLUGS and len(d.entries) >= MIN_RANKED_PER_DIVISION
    )
    counts["thin_weight_divisions"] = sum(
        1 for d in divisions
        if d.slug not in P4P_SLUGS and len(d.entries) < MIN_RANKED_FLOOR
    )
    missing_divisions = len(set(expected_slugs) - {d.slug for d in divisions})
    allowed_gaps = len(expected_slugs) - min_divisions
    return (
        len(divisions) < min_divisions
        or counts["unmapped_divisions"] > 0
        or counts["rows_parsed"] < min_rows
        or counts["full_mens_divisions"] < MIN_FULL_MENS_DIVISIONS
        or missing_divisions + counts["thin_weight_divisions"] > allowed_gaps
    )


def _record_row(record: RankingRecord) -> tuple:
    """The comparable shape of a row, as latest_rankings_snapshot returns it."""
    return (
        record.division,
        record.rank_position,
        record.is_champion,
        record.fighter_name,
        record.fighter_id,
        record.rank_change,
    )


def _same_snapshot(rows: list[tuple], latest: list[tuple] | None) -> bool:
    """True when the content about to be written equals the last snapshot
    (same positions, champions, names, fighter ids and arrows; for the Meta
    table also the same "Last updated" text). Order does not matter."""
    if not latest:
        return False
    return Counter(rows) == Counter(tuple(row) for row in latest)


def _media_unchanged(
    records: list[RankingRecord],
    updated_text: str | None,
    latest: list[tuple] | None,
    *,
    with_text: bool,
) -> bool:
    """«Sin cambios» for the media table [dat-5].

    With migration 041 the «Last updated» text is part of the content, as in
    the Meta table: a stored NULL (every snapshot before 041) against today's
    text is a change ONCE, and that run stores the text. A page that lost its
    footer (updated_text None) compares the ranking alone: rewriting it with
    NULL would make the web date it today. Without 041 (`with_text` False),
    the old comparison.
    """
    rows = [_record_row(r) for r in records]
    if not with_text:
        return _same_snapshot(rows, latest)
    if updated_text is None:
        return _same_snapshot(rows, None if latest is None else [tuple(row)[:6] for row in latest])
    return _same_snapshot([(*row, updated_text) for row in rows], latest)


# Counters of the Meta table copied to the summary with a "meta_" prefix.
META_COUNT_KEYS = (
    "divisions_parsed", "rows_parsed", "full_mens_divisions", "thin_weight_divisions",
    "unmapped_divisions", "duplicate_groupings", "rank_mismatches",
    "matched", "matched_folded", "unmatched",
)


def scrape_rankings(snapshot_date: date | None = None, dry_run: bool = False) -> Counter:
    settings = get_settings()
    snapshot = snapshot_date or date.today()
    counts: Counter = Counter()
    counts["snapshot_date"] = snapshot.isoformat()

    html, source_url = _fetch_rankings_html(settings)
    counts["source_url"] = source_url

    # ---- media ranking («All Rankings») -> rankings
    divisions = _parse_rankings(html, counts)
    media_ok = not _guard_trips(
        divisions, counts,
        expected_slugs=set(DIVISION_SLUGS.values()),
        min_divisions=MIN_DIVISIONS,
        min_rows=MIN_TOTAL_ROWS,
    )
    counts["written"] = 0
    if not media_ok:
        counts["guarda_rankings"] = 1
        LOGGER.warning(
            "Guarda de rankings: %d divisiones (minimo %d), %d cabeceras sin mapear, "
            "%d filas (minimo %d) y %d divisiones masculinas con %d+ puestos (minimo %d) "
            "en %s. No se borra ni se escribe el snapshot %s.",
            len(divisions), MIN_DIVISIONS, counts["unmapped_divisions"],
            counts["rows_parsed"], MIN_TOTAL_ROWS,
            counts["full_mens_divisions"], MIN_RANKED_PER_DIVISION,
            MIN_FULL_MENS_DIVISIONS, source_url, snapshot.isoformat(),
        )

    # ---- Meta ranking («All Meta Rankings») -> rankings_meta
    meta_counts: Counter = Counter()
    meta_divisions = _parse_meta_rankings(html, meta_counts)
    meta_updated_text = _parse_updated_text(html, "meta")
    counts["meta_written"] = 0
    if meta_counts["block_missing"]:
        meta_ok = False
        counts["meta_sin_bloque"] = 1
        LOGGER.warning(
            "No hay bloque %r (ranking Meta) en %s: se escribe solo el de periodistas "
            "(rankings) y rankings_meta se queda como estaba.",
            META_BLOCK_TITLE, source_url,
        )
    else:
        meta_ok = not _guard_trips(
            meta_divisions, meta_counts,
            expected_slugs=META_DIVISION_SLUGS,
            min_divisions=MIN_META_DIVISIONS,
            min_rows=MIN_META_TOTAL_ROWS,
        )
        if not meta_ok:
            counts["guarda_rankings_meta"] = 1
            LOGGER.warning(
                "Guarda del ranking Meta: %d divisiones (minimo %d), %d cabeceras sin "
                "mapear, %d filas (minimo %d), %d divisiones masculinas llenas (minimo %d). "
                "No se borra ni se escribe rankings_meta del %s.",
                meta_counts["divisions_parsed"], MIN_META_DIVISIONS,
                meta_counts["unmapped_divisions"], meta_counts["rows_parsed"],
                MIN_META_TOTAL_ROWS, meta_counts["full_mens_divisions"],
                MIN_FULL_MENS_DIVISIONS, snapshot.isoformat(),
            )

    if not media_ok and not meta_ok:
        for key in META_COUNT_KEYS:
            counts[f"meta_{key}"] = meta_counts[key]
        return counts

    with connect(settings.database_url) as connection:
        # Read first: the upsert is a write, and a dry run or an unchanged
        # snapshot must write nothing (Codex, 15-dic). Only a real run on a
        # database without the UFC row creates it.
        promotion_id = get_ufc_promotion_id(connection)
        if promotion_id is None and not dry_run:
            promotion_id = ensure_ufc_promotion(connection)
            connection.commit()
        fighters = get_all_fighters(connection)
        counts["fighters_in_db"] = len(fighters)

        if media_ok:
            records = _build_records(divisions, promotion_id, snapshot, fighters, counts)
            counts["total_rows"] = len(records)
            # [dat-5] ufc.com's own date for this table, kept with each row
            # (migration 041) so the web shows it instead of the day we collected it.
            media_updated_text = _parse_updated_text(html, "media")
            counts["updated_text"] = media_updated_text or ""
            with_text = rankings_have_updated_text(connection)
            if not with_text:
                counts["texto_sin_columna"] = 1
                LOGGER.warning(
                    "Falta la columna rankings.ufc_updated_text (migracion 041 sin aplicar): "
                    "el ranking de periodistas se guarda sin la fecha de ufc.com."
                )
            latest = (
                None if promotion_id is None  # dry run, no UFC row yet: nothing to compare
                else latest_rankings_snapshot(
                    connection, promotion_id, snapshot, with_text=with_text
                )
            )
            if _media_unchanged(records, media_updated_text, latest, with_text=with_text):
                counts["sin_cambios"] = 1
                LOGGER.info(
                    "Rankings (periodistas) sin cambios desde el ultimo snapshot: "
                    "no se escribe el del %s.", snapshot.isoformat(),
                )
            elif dry_run:
                LOGGER.info("Dry run: not writing %s rows", len(records))
            else:
                try:
                    deleted = delete_rankings_for_snapshot(connection, promotion_id, snapshot)
                    counts["deleted_existing"] = deleted
                    for record in records:
                        if with_text:
                            insert_ranking(
                                connection, record,
                                with_text=True, ufc_updated_text=media_updated_text,
                            )
                        else:
                            insert_ranking(connection, record)
                    connection.commit()
                    counts["written"] = len(records)
                except Exception:
                    connection.rollback()
                    raise

        if meta_ok:
            meta_records = _build_records(
                meta_divisions, promotion_id, snapshot, fighters, meta_counts
            )
            counts["meta_total_rows"] = len(meta_records)
            counts["meta_updated_text"] = meta_updated_text or ""
            meta_rows = [(*_record_row(r), meta_updated_text) for r in meta_records]
            try:
                latest_meta = latest_rankings_meta_snapshot(connection, snapshot)
                if _same_snapshot(meta_rows, latest_meta):
                    counts["meta_sin_cambios"] = 1
                    LOGGER.info(
                        "Ranking Meta sin cambios desde el ultimo snapshot: "
                        "no se escribe el del %s.", snapshot.isoformat(),
                    )
                elif dry_run:
                    LOGGER.info("Dry run: not writing %s Meta rows", len(meta_records))
                else:
                    counts["meta_deleted_existing"] = delete_rankings_meta_for_snapshot(
                        connection, snapshot
                    )
                    for record in meta_records:
                        insert_ranking_meta(connection, record, meta_updated_text)
                    connection.commit()
                    counts["meta_written"] = len(meta_records)
            except MetaTableMissing as exc:
                # The media ranking is already committed; this one waits for
                # migration 040. Red on purpose (see main), not a crash.
                connection.rollback()
                counts["meta_tabla_ausente"] = 1
                LOGGER.warning(
                    "Falta la tabla rankings_meta (migracion 040 sin aplicar): el ranking "
                    "Meta no se guarda. %s", exc,
                )
            except Exception:
                connection.rollback()
                raise

    for key in META_COUNT_KEYS:
        counts[f"meta_{key}"] = meta_counts[key]
    return counts


def _build_summary(counts: Counter) -> str:
    keys = [
        "snapshot_date", "source_url", "guarda_rankings", "media_block_missing",
        "divisions_parsed",
        "rows_parsed", "full_mens_divisions", "thin_weight_divisions",
        "divisions", "champions", "ranked",
        "total_rows", "matched", "matched_folded", "unmatched", "fighters_in_db",
        "unmapped_divisions", "duplicate_groupings", "rank_mismatches",
        "correcciones_aplicadas", "correcciones_ya_no_necesarias",
        "correcciones_sin_efecto", "correcciones_caducadas",
        "sin_cambios", "deleted_existing", "written",
        # [dat-5] ufc.com's «Last updated» of the media tab (migration 041)
        "updated_text", "texto_sin_columna",
        # [R1] the Meta table (rankings_meta)
        "meta_sin_bloque", "guarda_rankings_meta", "meta_tabla_ausente",
        "meta_updated_text",
        *(f"meta_{key}" for key in META_COUNT_KEYS),
        "meta_total_rows", "meta_sin_cambios", "meta_deleted_existing", "meta_written",
    ]
    return json.dumps({key: counts.get(key, 0) for key in keys}, indent=2)


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape UFC rankings into the rankings table.")
    parser.add_argument("--dry-run", action="store_true", help="Parse + match but do not write to the DB.")
    parser.add_argument(
        "--snapshot-date",
        type=lambda s: date.fromisoformat(s),
        default=None,
        help="Override snapshot date (YYYY-MM-DD). Defaults to today.",
    )
    args = parser.parse_args()
    configure_logging()
    counts = scrape_rankings(snapshot_date=args.snapshot_date, dry_run=args.dry_run)
    print(_build_summary(counts))
    if counts.get("guarda_rankings"):
        # Red on purpose: the cron must warn, and the old snapshot stays live.
        sys.exit(
            "Guarda de rankings: snapshot NO reemplazado "
            f"({counts.get('divisions_parsed', 0)} divisiones, "
            f"{counts.get('unmapped_divisions', 0)} sin mapear, "
            f"{counts.get('rows_parsed', 0)} filas, "
            f"{counts.get('full_mens_divisions', 0)} divisiones masculinas llenas)."
        )
    if counts.get("guarda_rankings_meta"):
        # [R1] Same rule for the Meta table: the parser broke, someone must look.
        sys.exit(
            "Guarda del ranking Meta: rankings_meta NO reemplazado "
            f"({counts.get('meta_divisions_parsed', 0)} divisiones, "
            f"{counts.get('meta_rows_parsed', 0)} filas). El de periodistas si se escribio."
        )
    if counts.get("meta_tabla_ausente"):
        sys.exit(
            "Falta la tabla rankings_meta: aplicar la migracion 040. "
            "El ranking de periodistas si se escribio."
        )
    if counts.get("texto_sin_columna"):
        # [dat-5] The ranking itself is fine; the web keeps showing the day we
        # collected it until someone applies 041. Red so that someone does.
        media = (
            "El ranking de periodistas si se escribio, sin la fecha de ufc.com."
            if counts.get("written")
            else "El ranking de periodistas estaba sin cambios: no se escribio nada."
        )
        sys.exit(f"Falta la columna rankings.ufc_updated_text: aplicar la migracion 041. {media}")
    # A page without the Meta block (meta_sin_bloque) only warns: ufc.com may
    # drop the tab, and that is not a broken parser.


if __name__ == "__main__":
    main()
