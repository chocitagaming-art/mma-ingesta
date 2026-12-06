"""Scheduled rounds of the coming cards, from ESPN's scoreboard [n-6].

ufc.com publishes NO round count on its cards, so ``upcoming_events`` can only
guess: 5 for bout_order 1 or a "Title Bout", else 3. That guess is wrong for a
non-title 5-round co-main: Garry vs. Amosov (fight 21246, 5-dic-2026) was
stored at 3 and finished in R4 3:44, and UFC 335's co-main (Pereira vs.
Pavlovich, fight 19244) sat at 3 the week of the fight. ESPN's scoreboard does
publish it, before the night, in ``competitions[].format.regulation.periods``.

This pass reads the scoreboard for the coming weeks (one request), maps each
competition onto its DB bout exactly like the live updater does (ESPN athlete
id first, strict name match second, then the pair inside the matched event),
and writes ``fights.scheduled_rounds`` with a guarded UPDATE:

  * only on bouts WITHOUT a result: once a bout is fought its rounds are
    ufcstats' business ("Time format: 5 Rnd", backfill_results);
  * never on a cancelled row;
  * a no-op when the value is already right (``IS DISTINCT FROM``), so the
    daily run only counts real changes.

It runs as a step of refresh_upcoming, AFTER link_upcoming (a name-only slot
has no fighter id to resolve) and after upcoming_events, whose upsert no longer
re-imposes its guess on a slot that did not change.

Usage:
    python -m src.scrapers.scheduled_rounds_espn --dry-run
    python -m src.scrapers.scheduled_rounds_espn
    python -m src.scrapers.scheduled_rounds_espn --dates 20261212
"""

from __future__ import annotations

import argparse
import json
import logging
from collections import Counter
from datetime import date, timedelta

from .config import get_settings
from .db import connect
from .espn import _build_exact_name_index, _build_normalized_name_index, build_espn_session
from .espn_live_results import LiveEvent, _resolve_bout, fetch_scoreboard, match_db_event, parse_scoreboard
from .logging_config import configure_logging
from .repositories.fighters import get_all_fighters

LOGGER = logging.getLogger(__name__)

# How far ahead to look. ESPN lists the next cards weeks in advance; three
# weeks covers the next three Saturdays, and the day before catches a card
# whose US date is still "yesterday" in UTC.
DAYS_BACK = 1
DAYS_AHEAD = 21

UPDATE_SQL = """
    UPDATE fights SET scheduled_rounds = %s, updated_at = NOW()
     WHERE id = %s
       AND scheduled_rounds IS DISTINCT FROM %s
       AND winner_id IS NULL
       AND method IS NULL
       AND status IS DISTINCT FROM 'cancelled'
    RETURNING id
"""


def dates_window(today: date | None = None) -> str:
    """'YYYYMMDD-YYYYMMDD' from yesterday to three weeks ahead."""
    today = today or date.today()
    start = today - timedelta(days=DAYS_BACK)
    end = today + timedelta(days=DAYS_AHEAD)
    return f"{start:%Y%m%d}-{end:%Y%m%d}"


def sync_scheduled_rounds(
    connection, events: list[LiveEvent], promotion_id: int, *, dry_run: bool
) -> Counter:
    """Write ESPN's scheduled rounds onto the matching bouts without a result."""
    counts: Counter = Counter()
    fighters = get_all_fighters(connection)
    exact_index = _build_exact_name_index(fighters)
    normalized_index = _build_normalized_name_index(fighters)
    for event in events:
        event_id = match_db_event(connection, event, promotion_id)
        if event_id is None:
            counts["events_unmatched"] += 1
            LOGGER.info("No DB event for ESPN %r (%s)", event.name, event.start_utc)
            continue
        counts["events_matched"] += 1
        try:
            for fight in event.fights:
                if fight.scheduled_rounds is None:
                    counts["scheduled_rounds_no_format"] += 1
                    continue
                if fight.completed or fight.state == "post":
                    counts["scheduled_rounds_skipped_finished"] += 1
                    continue
                bout = _resolve_bout(
                    connection, event_id, fight, exact_index, normalized_index, counts
                )
                if bout is None:
                    continue
                _red_id, _blue_id, fight_id = bout
                if dry_run:
                    counts["scheduled_rounds_would_check"] += 1
                    continue
                with connection.cursor() as cursor:
                    cursor.execute(
                        UPDATE_SQL, (fight.scheduled_rounds, fight_id, fight.scheduled_rounds)
                    )
                    changed = cursor.rowcount
                if changed:
                    counts["scheduled_rounds_changed"] += 1
                    LOGGER.info(
                        "  fight %s (%s vs %s) -> %s rounds (ESPN)",
                        fight_id, fight.red_name, fight.blue_name, fight.scheduled_rounds,
                    )
                else:
                    counts["scheduled_rounds_unchanged"] += 1
            if dry_run:
                connection.rollback()
            else:
                connection.commit()
        except Exception:  # noqa: BLE001 - one bad event must not stop the rest
            connection.rollback()
            counts["event_errors"] += 1
            LOGGER.exception("Failed to sync scheduled rounds for ESPN %r", event.name)
    return counts


def refresh_scheduled_rounds(dry_run: bool = False, dates: str | None = None) -> Counter:
    settings = get_settings()
    window = dates or dates_window()
    # Same session as the live updater: site.api.espn.com answers 403 to a
    # custom User-Agent (see espn.build_espn_session).
    session = build_espn_session()
    events = parse_scoreboard(fetch_scoreboard(session, window))
    counts: Counter = Counter({"scoreboard_events": len(events)})
    if not events:
        return counts
    with connect(settings.database_url) as connection:
        counts.update(
            sync_scheduled_rounds(connection, events, settings.promotion_id_ufc, dry_run=dry_run)
        )
    return counts


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--dry-run", action="store_true", help="Resolve and report, no writes.")
    parser.add_argument("--dates", default=None, help="ESPN dates: YYYYMMDD or YYYYMMDD-YYYYMMDD.")
    args = parser.parse_args()
    counts = refresh_scheduled_rounds(dry_run=args.dry_run, dates=args.dates)
    print(json.dumps(dict(counts), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
