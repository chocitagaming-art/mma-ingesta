"""Scrape the official UFC rankings (pound-for-pound + per-division top 15 + champions)
and load them into the `rankings` table.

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
    insert_ranking,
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


def _parse_rankings(html: str, counts: Counter) -> list[ParsedDivision]:
    soup = BeautifulSoup(html, "lxml")
    # ufc.com renders each weight division's view-grouping TWICE (a desktop block and
    # a mobile block with identical content); the P4P groupings appear once. Parsing
    # every block verbatim emits duplicate (slug, rank_position) rows — the root cause
    # of the doubled 2026-06-24 snapshot. We collapse to one division per slug, keeping
    # the richer block, so the load stays a clean 13 divisions / ~206 rows.
    by_slug: dict[str, ParsedDivision] = {}
    for grouping in soup.select("div.view-grouping"):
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
            change_cell = row.select_one("td.views-field-weight-class-rank-change")
            # Rank is derived from DOM row order, which is authoritative. The page's
            # printed number is unreliable (ufc.com has duplicated e.g. "6" twice and
            # skipped "7" in some women's divisions); we only use it to flag mismatches.
            position = len(entries) + 1
            rank_cell = row.select_one("td.views-field-weight-class-rank")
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


def scrape_rankings(snapshot_date: date | None = None, dry_run: bool = False) -> Counter:
    settings = get_settings()
    snapshot = snapshot_date or date.today()
    counts: Counter = Counter()
    counts["snapshot_date"] = snapshot.isoformat()

    html, source_url = _fetch_rankings_html(settings)
    counts["source_url"] = source_url
    divisions = _parse_rankings(html, counts)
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
    missing_divisions = len(set(DIVISION_SLUGS.values())) - len(divisions)
    allowed_gaps = len(set(DIVISION_SLUGS.values())) - MIN_DIVISIONS

    if (
        len(divisions) < MIN_DIVISIONS
        or counts["unmapped_divisions"] > 0
        or counts["rows_parsed"] < MIN_TOTAL_ROWS
        or counts["full_mens_divisions"] < MIN_FULL_MENS_DIVISIONS
        or missing_divisions + counts["thin_weight_divisions"] > allowed_gaps
    ):
        counts["guarda_rankings"] = 1
        counts["written"] = 0
        LOGGER.warning(
            "Guarda de rankings: %d divisiones (minimo %d), %d cabeceras sin mapear, "
            "%d filas (minimo %d) y %d divisiones masculinas con %d+ puestos (minimo %d) "
            "en %s. No se borra ni se escribe el snapshot %s.",
            len(divisions), MIN_DIVISIONS, counts["unmapped_divisions"],
            counts["rows_parsed"], MIN_TOTAL_ROWS,
            counts["full_mens_divisions"], MIN_RANKED_PER_DIVISION,
            MIN_FULL_MENS_DIVISIONS, source_url, snapshot.isoformat(),
        )
        return counts

    with connect(settings.database_url) as connection:
        promotion_id = ensure_ufc_promotion(connection)
        connection.commit()
        fighters = get_all_fighters(connection)
        counts["fighters_in_db"] = len(fighters)
        records = _build_records(divisions, promotion_id, snapshot, fighters, counts)
        counts["total_rows"] = len(records)

        if dry_run:
            LOGGER.info("Dry run: not writing %s rows", len(records))
            counts["written"] = 0
            return counts

        try:
            deleted = delete_rankings_for_snapshot(connection, promotion_id, snapshot)
            counts["deleted_existing"] = deleted
            for record in records:
                insert_ranking(connection, record)
            connection.commit()
            counts["written"] = len(records)
        except Exception:
            connection.rollback()
            raise
    return counts


def _build_summary(counts: Counter) -> str:
    keys = [
        "snapshot_date", "source_url", "guarda_rankings", "divisions_parsed",
        "rows_parsed", "full_mens_divisions", "thin_weight_divisions",
        "divisions", "champions", "ranked",
        "total_rows", "matched", "matched_folded", "unmatched", "fighters_in_db",
        "unmapped_divisions", "duplicate_groupings", "rank_mismatches",
        "correcciones_aplicadas", "correcciones_ya_no_necesarias",
        "correcciones_sin_efecto", "correcciones_caducadas",
        "deleted_existing", "written",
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


if __name__ == "__main__":
    main()
