"""Fetch MMA moneyline (h2h) odds from The Odds API and populate
``fights.odds_red`` / ``fights.odds_blue`` for UPCOMING bouts, so the UI can show
the market favorite + implied probability (#41).

The Odds API gives upcoming MMA events across all promotions with decimal odds per
bookmaker. We average each fighter's price across bookmakers (consensus), match the
two priced fighters to one of our upcoming UFC fights by name (diacritic-insensitive,
either corner orientation, plus a small alias table for spellings beyond fuzzy
reach), and write the consensus odds onto the right corner.
Only UFC fights in our DB will match; everything else is skipped.

Usage::

    python -m src.scrapers.odds --dry-run   # show matches, write nothing
    python -m src.scrapers.odds             # apply odds to matched fights
"""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass

import requests

from .config import get_settings
from .db import connect, cursor
from .identity import BOT_USER_AGENT
from .logging_config import configure_logging
from .matching import fold, fold_ratio

LOGGER = logging.getLogger(__name__)

ODDS_API_URL = (
    "https://api.the-odds-api.com/v4/sports/mma_mixed_martial_arts/odds/"
)
# Both fighters of a bout must match, so a comparatively loose per-name cutoff is
# still safe (two unrelated names rarely both coincide).
MATCH_THRESHOLD = 0.85

# The Odds API name (folded) -> canonical name in the fighters table, for fighters
# whose bookmaker name sits beyond fuzzy reach of the stored one. Same precedent as
# rankings.NAME_ALIASES and wiki_bonuses.NAME_ALIASES. The alias is tried IN
# ADDITION to the literal API name, and it only lifts that one corner: the other
# fighter of the bout must still reach MATCH_THRESHOLD on its own.
NAME_ALIASES: dict[str, str] = {
    # fold_ratio 0.846; given_name_diminutive_match misses it too, because
    # "timothy" does not start with "timmy".
    "timothy cuamba": "Timmy Cuamba",
    # Her maiden name (fold_ratio 0.606 against the married one we store).
    "katlyn chookagian": "Katlyn Cerminara",
    # UFC 333 (24-oct-2026), read from the free /events list on 21-oct: the
    # full given names (fold_ratio 0.848 and 0.824 against what we store).
    "ramazonbek temirov": "Ramazan Temirov",
    "abusupyian magomedov": "Abus Magomedov",
    # UFC Fight Night 1105 (5-dec-2026), read from The Odds API on 3-dec:
    # 0.692, 0.786 and 0.733 against what we store.
    "ian garry": "Ian Machado Garry",
    "marco tulio silva": "Marco Tulio",
    "enrique hecher sosa": "Hecher Sosa",
    # UFC 335 (12-dec-2026), fight 21458: the API's full given name scores
    # 0.786 against the "Chris" we store, so the bout went unpriced.
    "christopher ewert": "Chris Ewert",
}


@dataclass
class FightRow:
    id: int
    red_name: str
    blue_name: str


def fetch_odds(api_key: str, *, timeout: int = 30) -> list[dict]:
    """Fetch upcoming MMA h2h odds (decimal) from The Odds API."""
    response = requests.get(
        ODDS_API_URL,
        params={
            "apiKey": api_key,
            "regions": "us",
            "markets": "h2h",
            "oddsFormat": "decimal",
        },
        # The key identifies the account; the UA still says who we are, like
        # every other request (owner's rule, b-apis-clave).
        headers={"User-Agent": BOT_USER_AGENT},
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json()


def consensus_prices(event: dict) -> dict[str, float]:
    """Average decimal price per fighter across every bookmaker's h2h market."""
    totals: dict[str, list[float]] = {}
    for bookmaker in event.get("bookmakers", []):
        for market in bookmaker.get("markets", []):
            if market.get("key") != "h2h":
                continue
            for outcome in market.get("outcomes", []):
                name = outcome.get("name")
                price = outcome.get("price")
                if name and isinstance(price, (int, float)):
                    totals.setdefault(name, []).append(float(price))
    return {name: sum(values) / len(values) for name, values in totals.items() if values}


def _name_score(api_name: str, stored_name: str) -> float:
    """fold_ratio of an API fighter name against a stored one, via its alias too."""
    score = fold_ratio(api_name, stored_name)
    alias = NAME_ALIASES.get(fold(api_name))
    if alias is not None:
        score = max(score, fold_ratio(alias, stored_name))
    return score


def best_match(
    prices: dict[str, float], fights: list[FightRow]
) -> tuple[int, float, float, float] | None:
    """Map the two priced fighters onto an upcoming fight (either corner order).

    Each name is scored with :func:`_name_score` (literal name or its
    :data:`NAME_ALIASES` entry). Returns ``(fight_id, odds_red, odds_blue, score)``
    for the best-matching fight at or above :data:`MATCH_THRESHOLD`, or ``None``
    if nothing matches.
    """
    names = list(prices.keys())
    if len(names) != 2:
        return None
    first, second = names

    best: tuple[int, float, float, float] | None = None
    for fight in fights:
        # Orientation A: first->red, second->blue. Orientation B: swapped.
        score_a = min(
            _name_score(first, fight.red_name), _name_score(second, fight.blue_name)
        )
        score_b = min(
            _name_score(first, fight.blue_name), _name_score(second, fight.red_name)
        )
        if score_a >= score_b:
            score, odds_red, odds_blue = score_a, prices[first], prices[second]
        else:
            score, odds_red, odds_blue = score_b, prices[second], prices[first]
        if best is None or score > best[3]:
            best = (fight.id, odds_red, odds_blue, score)

    if best is not None and best[3] >= MATCH_THRESHOLD:
        return best
    return None


def _upcoming_fights(database_url: str) -> list[FightRow]:
    fights: list[FightRow] = []
    with connect(database_url) as connection:
        with cursor(connection) as db_cursor:
            db_cursor.execute(
                """
                select fi.id, r.name as red_name, b.name as blue_name
                from fights fi
                join events e on e.id = fi.event_id
                join fighters r on r.id = fi.fighter_red_id
                join fighters b on b.id = fi.fighter_blue_id
                where e.status = 'upcoming'
                  -- [i5] a cancelled twin of the pair must not take the odds
                  and fi.status is distinct from 'cancelled'
                """
            )
            for row in db_cursor.fetchall():
                fights.append(
                    FightRow(
                        id=row["id"],
                        red_name=row["red_name"],
                        blue_name=row["blue_name"],
                    )
                )
    return fights


def _apply_odds(
    database_url: str, updates: list[tuple[int, float, float]]
) -> None:
    with connect(database_url) as connection:
        with cursor(connection) as db_cursor:
            for fight_id, odds_red, odds_blue in updates:
                db_cursor.execute(
                    "update fights set odds_red = %s, odds_blue = %s where id = %s",
                    (round(odds_red, 3), round(odds_blue, 3), fight_id),
                )
        connection.commit()


def run(*, dry_run: bool = False) -> int:
    settings = get_settings()
    if not settings.odds_api_key:
        raise SystemExit("ODDS_API_KEY is not set in the environment or .env file.")

    events = fetch_odds(settings.odds_api_key)
    fights = _upcoming_fights(settings.database_url)

    updates: list[tuple[int, float, float]] = []
    seen: set[int] = set()
    for event in events:
        prices = consensus_prices(event)
        match = best_match(prices, fights)
        if match is None:
            continue
        fight_id, odds_red, odds_blue, score = match
        if fight_id in seen:
            continue
        seen.add(fight_id)
        updates.append((fight_id, odds_red, odds_blue))
        LOGGER.info(
            "matched fight %s: odds_red=%.2f odds_blue=%.2f (score %.2f)",
            fight_id,
            odds_red,
            odds_blue,
            score,
        )

    print(
        f"{len(events)} odds events, {len(fights)} upcoming fights, "
        f"{len(updates)} matched"
    )
    if dry_run:
        for fight_id, odds_red, odds_blue in updates[:25]:
            print(f"  fight {fight_id}: odds_red={odds_red:.2f} odds_blue={odds_blue:.2f}")
        return len(updates)

    _apply_odds(settings.database_url, updates)
    print(f"applied odds to {len(updates)} fights")
    return len(updates)


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show matches without writing to the database",
    )
    args = parser.parse_args()
    run(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
