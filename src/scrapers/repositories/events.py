from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

from psycopg2.extensions import connection as PgConnection

from ..matching import strip_accents
from ..models import EventRecord


@dataclass(frozen=True)
class EventMetaRecord:
    name: str
    event_date: date | None
    start_time: datetime | None
    location: str | None
    promotion_id: int
    status: str
    image_url: str | None
    tagline: str | None
    broadcast: str | None
    ticket_url: str | None
    headliner: str | None
    source: str
    source_id: str
    # Section start times (migration 011 / BE6). None = "not announced by
    # ufc.com yet" and never overwrites a stored value (COALESCE below); the
    # defaults keep old constructions valid.
    prelims_time: datetime | None = None
    early_prelims_time: datetime | None = None


def estelar_resuelto_sql(alias: str = "e") -> str:
    """SQL predicate: the event's main bout already has a result.

    The main bout is the first live bout by bout_order (cancelled rows skipped),
    and "result" is winner_id or method, so a draw or a no contest (method set,
    winner NULL) counts as finished too. Same rule as MAIN_EVENT_FINISHED_SQL in
    mma-app (src/lib/queries/events.ts), minus its live_fight_stats 'post'
    signal: here only the stored result is trusted.

    Used to close an event that ufc.com keeps listing after it happened
    (upcoming_events) and to look for its bonuses (wiki_bonuses). The 1105
    (5-dic-2026) stayed 'upcoming' the next day with its main event decided.
    """
    return f"""COALESCE((
        SELECT f.winner_id IS NOT NULL OR f.method IS NOT NULL
        FROM fights f
        WHERE f.event_id = {alias}.id
          AND f.status IS DISTINCT FROM 'cancelled'
          AND f.bout_order IS NOT NULL
        ORDER BY f.bout_order ASC, f.id ASC
        LIMIT 1
    ), false)"""


def upsert_event_meta(connection: PgConnection, event: EventMetaRecord) -> int:
    """Upsert an event by (source, source_id), returning its id. Used for upcoming
    events scraped from ufc.com; leaves the existing ufcstats events untouched.

    A 'completed' event whose stored event_date is already past is NEVER reopened,
    in both branches: ufc.com keeps listing a card for a day or two after it
    happens and this writer always sends status='upcoming', so before 6-dic-2026
    every close (by absence or by result) was undone by the very next write. A
    'completed' event with a FUTURE date is still reopened on purpose: that is a
    wrong close (event 1085, Paris, flipped while months away) healing itself."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT id FROM events WHERE source = %s AND source_id = %s",
            (event.source, event.source_id),
        )
        row = cursor.fetchone()
        if row:
            event_id = int(row[0])
            cursor.execute(
                """
                UPDATE events SET
                    name = %s, event_date = %s, start_time = %s, location = %s,
                    promotion_id = %s,
                    -- Never reopen a finished event (see the docstring). In an
                    -- UPDATE every column on the right is the OLD value, so this
                    -- reads the stored status and date, not the new ones.
                    status = CASE
                        WHEN status = 'completed' AND event_date < CURRENT_DATE
                        THEN status ELSE %s END,
                    -- F7 hardening: optional metadata that ufc.com may omit in a
                    -- partial re-scrape must never be wiped to NULL (a poster,
                    -- tagline, broadcast, ticket link or headliner already stored
                    -- stays). The core fields above DO update (status flips,
                    -- corrected date/location). Same policy as prelims_time (BE6).
                    image_url = COALESCE(%s, image_url),
                    tagline = COALESCE(%s, tagline),
                    broadcast = COALESCE(%s, broadcast),
                    ticket_url = COALESCE(%s, ticket_url),
                    headliner = COALESCE(%s, headliner),
                    prelims_time = COALESCE(%s, prelims_time),
                    early_prelims_time = COALESCE(%s, early_prelims_time)
                WHERE id = %s
                """,
                (
                    event.name, event.event_date, event.start_time, event.location,
                    event.promotion_id, event.status, event.image_url, event.tagline,
                    event.broadcast, event.ticket_url, event.headliner,
                    event.prelims_time, event.early_prelims_time, event_id,
                ),
            )
            return event_id
        # The (source, source_id) lookup above missed, so this is a new ufc.com card.
        # It can still collide with an existing row on the events_name_date_promotion_key
        # natural key (migration 007) — e.g. the ufcstats historical twin once the date
        # arrives. ON CONFLICT DO UPDATE merges the upcoming metadata onto that row
        # instead of raising IntegrityError or inserting a duplicate.
        cursor.execute(
            """
            INSERT INTO events (
                name, event_date, start_time, location, promotion_id, status,
                image_url, tagline, broadcast, ticket_url, headliner, source,
                source_id, prelims_time, early_prelims_time
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (name, event_date, promotion_id) DO UPDATE SET
                start_time = EXCLUDED.start_time, location = EXCLUDED.location,
                -- Same "never reopen a finished event" as the UPDATE branch.
                status = CASE
                    WHEN events.status = 'completed'
                         AND events.event_date < CURRENT_DATE
                    THEN events.status ELSE EXCLUDED.status END,
                source = EXCLUDED.source, source_id = EXCLUDED.source_id,
                -- F7 hardening: same "never wipe optional metadata with NULL" as
                -- the UPDATE branch. Merging a ufc.com card onto its ufcstats
                -- twin fills these when present; a later partial scrape keeps them.
                image_url = COALESCE(EXCLUDED.image_url, events.image_url),
                tagline = COALESCE(EXCLUDED.tagline, events.tagline),
                broadcast = COALESCE(EXCLUDED.broadcast, events.broadcast),
                ticket_url = COALESCE(EXCLUDED.ticket_url, events.ticket_url),
                headliner = COALESCE(EXCLUDED.headliner, events.headliner),
                -- Section times (BE6): never overwrite with NULL.
                prelims_time = COALESCE(EXCLUDED.prelims_time, events.prelims_time),
                early_prelims_time = COALESCE(EXCLUDED.early_prelims_time, events.early_prelims_time)
            RETURNING id
            """,
            (
                event.name, event.event_date, event.start_time, event.location,
                event.promotion_id, event.status, event.image_url, event.tagline,
                event.broadcast, event.ticket_url, event.headliner, event.source,
                event.source_id, event.prelims_time, event.early_prelims_time,
            ),
        )
        return int(cursor.fetchone()[0])


def set_event_faceoff_video(
    connection: PgConnection, event_id: int, video_id: str, title: str | None = None
) -> bool:
    """Store the UFC face-off (careo) YouTube video id for an event (migration 022).

    FIRST-WRITER-WINS for the id: only fills while NULL, so a later noisy match
    can never overwrite a good one and daily re-runs are idempotent.

    The title (migration 029) is what stops the page from labelling a video it
    never checked -- see the 029 comments and the 17-second short of 16-sep-2026.
    It is written alongside the id, and it ALSO backfills on a row whose id we
    already matched but whose title is still NULL: that is the only case where
    this touches an already-written row, and it cannot change which video is
    shown because the id must already be identical. Without that backfill the
    title would only ever reach rows written after this migration, and every
    careo already in the table would keep falling back to the hand-written
    label -- which is the exact failure the column exists to prevent.

    Returns True if a row was written."""
    if not video_id:
        return False
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE events
            SET faceoff_video_id = %s,
                faceoff_video_title = COALESCE(%s, faceoff_video_title)
            WHERE id = %s
              AND (
                faceoff_video_id IS NULL
                OR (faceoff_video_id = %s AND faceoff_video_title IS NULL AND %s IS NOT NULL)
              )
            """,
            (video_id, title, event_id, video_id, title),
        )
        return cursor.rowcount > 0


def set_event_weighin_video(
    connection: PgConnection, event_id: int, video_id: str | None, title: str | None
) -> bool:
    """Store the official UFC weigh-in (pesaje) video of an UPCOMING event.

    Written by the weigh-in pass of match_faceoffs. Three guards in the WHERE,
    and they are the point of this function:
      - ``weighin_video_id IS NULL``: it NEVER overwrites a value, so whatever
        the operator set by hand (scripts/fijar_videos_evento.py --pesaje, which
        does overwrite on purpose) always wins and re-runs are idempotent;
      - ``status = 'upcoming'``: it NEVER touches a completed card;
      - ``NOT EXISTS (... o.weighin_video_id = video_id)``: one weigh-in, one
        card. Two cards in the same city on back-to-back days (Road to UFC +
        Fight Night in Shanghai) could otherwise both get the same video, one
        run after the other.
    The id and its title travel together, the same rule as fijar_videos_evento:
    the page prints the title under the player, so an id without the title it
    was matched on would be a video nobody checked.

    Returns True if a row was written."""
    if not video_id:
        return False
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE events
            SET weighin_video_id = %s,
                weighin_video_title = %s
            WHERE id = %s
              AND status = 'upcoming'
              AND weighin_video_id IS NULL
              AND NOT EXISTS (SELECT 1 FROM events o WHERE o.weighin_video_id = %s)
            """,
            (video_id, title, event_id, video_id),
        )
        return cursor.rowcount > 0


def set_event_countdown_video(
    connection: PgConnection, event_id: int, video_id: str | None, title: str | None
) -> bool:
    """Store the official UFC Countdown (Full Episode) of an event (migration 038).

    Written by match_countdown. FIRST-WRITER-WINS, like the careo and the
    weigh-in, with two guards in the WHERE:
      - ``countdown_video_id IS NULL``: it NEVER overwrites, so whatever the
        operator set by hand (scripts/fijar_videos_evento.py --countdown, which
        does overwrite on purpose) always wins and re-runs are idempotent;
      - ``NOT EXISTS (... o.countdown_video_id = video_id)``: one Countdown,
        one card. It is only the LAST line: it protects a video some card
        already wrote, not one that no card wrote yet. Keeping a video that
        fits two cards off both, run after run (two Fight Nights at the Apex
        share the 'vegas' token), is match_countdown.run's job: the 7-day
        window and the neighbor cards (review of 11-dic).
    The NOT EXISTS alone does not hold under concurrency (two transactions on
    two cards can both pass it): the unique index of migration 039 does. Then
    this raises psycopg2.errors.UniqueViolation, and the caller rolls back
    (match_countdown.run skips that card and goes on).
    The id and its title travel together (the page prints the title under the
    player), the same rule as fijar_videos_evento.

    Returns True if a row was written."""
    if not video_id:
        return False
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE events
            SET countdown_video_id = %s, countdown_video_title = %s
            WHERE id = %s
              AND countdown_video_id IS NULL
              AND NOT EXISTS (SELECT 1 FROM events o WHERE o.countdown_video_id = %s)
            """,
            (video_id, title, event_id, video_id),
        )
        return cursor.rowcount > 0


def set_event_image(
    connection: PgConnection, event_id: int, image_url: str
) -> bool:
    """Store a poster/hero image URL for an event, FIRST-WRITER-WINS.

    Only fills while image_url is empty, so the historical poster backfill
    (backfill_event_images) never overwrites a poster already scraped by the
    upcoming-events flow and daily/repeat runs are idempotent (WHERE ... empty).
    Returns True if a row was written."""
    if not image_url:
        return False
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE events
            SET image_url = %s
            WHERE id = %s AND (image_url IS NULL OR image_url = '')
            """,
            (image_url, event_id),
        )
        return cursor.rowcount > 0


def get_event_id(
    connection: PgConnection,
    event: EventRecord,
) -> int | None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id
            FROM events
            WHERE name = %s
              AND event_date IS NOT DISTINCT FROM %s
              AND location IS NOT DISTINCT FROM %s
              AND promotion_id = %s
            """,
            (event.name, event.event_date, event.location, event.promotion_id),
        )
        row = cursor.fetchone()
        return int(row[0]) if row else None


# Tokens shared by ~every UFC card; useless for telling two cards apart, so they
# are dropped before comparing names (only headliner surnames / the card number
# remain as the discriminating signal).
_EVENT_STOPWORDS = {
    "ufc", "fight", "night", "on", "espn", "abc", "fox", "fx", "fuel", "tv",
    "vs", "the", "presents", "dana", "white", "s", "contender", "series", "tuf",
}


def _name_tokens(name: str) -> set[str]:
    folded = strip_accents((name or "").lower())
    return set(re.sub(r"[^a-z0-9 ]", " ", folded).split())


def _significant_tokens(name: str) -> set[str]:
    return _name_tokens(name) - _EVENT_STOPWORDS


def find_existing_event_id(connection: PgConnection, event: EventRecord) -> int | None:
    """Existing event id for this card, tolerant of cross-source name/location drift.

    ufc.com and ufcstats name and locate the same card differently (different
    location strings, 'vs' vs 'vs.', occasionally a numbered alias), so the exact
    (name, date, location, promotion) match used by get_event_id misses the twin and
    a fresh INSERT would create a DUPLICATE event. Fallback: among same-(date,
    promotion) events, match the one sharing a MEANINGFUL name token (a headliner
    surname or the card number, after dropping the ubiquitous 'ufc/fight/night/...'
    stopwords). A shared date alone is NOT enough — every UFC event has
    promotion_id=1 and the UFC can run two distinct cards on one date, so requiring a
    real name overlap lets the cross-source twin match while a genuinely different
    same-day card stays unmatched and gets imported. Used by both the historical
    importer (main.scrape_events) and the catch-up (import_recent_events).
    """
    exact = get_event_id(connection, event)
    if exact is not None:
        return exact
    if event.event_date is None:
        return None
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT id, name FROM events WHERE event_date = %s AND promotion_id = %s ORDER BY id",
            (event.event_date, event.promotion_id),
        )
        rows = cursor.fetchall()
    if not rows:
        return None
    target = _significant_tokens(event.name)
    if not target:
        return None  # nothing distinctive to match on -> treat as a new card
    best_id, best_overlap = None, 0
    for row_id, row_name in rows:  # ordered by id -> deterministic
        overlap = len(target & _significant_tokens(row_name))
        if overlap > best_overlap:
            best_overlap, best_id = overlap, int(row_id)
    # Require >=2 shared meaningful tokens (typically both headliner surnames). One
    # shared token can be coincidental; zero means a different card -> import it.
    return best_id if best_overlap >= 2 else None


def upsert_event(connection: PgConnection, event: EventRecord) -> int:
    with connection.cursor() as cursor:
        # Explicit target so the dedup fires against events_name_date_promotion_key
        # (migration 007). NULL natural-key columns bypass the conflict (a UNIQUE
        # treats NULLs as distinct), so those rows are always inserted as new.
        cursor.execute(
            """
            INSERT INTO events (name, event_date, location, promotion_id)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (name, event_date, promotion_id) DO NOTHING
            RETURNING id
            """,
            (event.name, event.event_date, event.location, event.promotion_id),
        )
        row = cursor.fetchone()
        if row:
            return int(row[0])
        # DO NOTHING fired: a row already holds this natural key. Look it up by the
        # SAME columns as the conflict target (NOT location, which is not part of the
        # key and can drift across sources) so the conflicting row is always found.
        cursor.execute(
            """
            SELECT id
            FROM events
            WHERE name = %s
              AND event_date IS NOT DISTINCT FROM %s
              AND promotion_id IS NOT DISTINCT FROM %s
            ORDER BY id
            LIMIT 1
            """,
            (event.name, event.event_date, event.promotion_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise RuntimeError(
                "upsert_event: ON CONFLICT fired but no row matched the natural key "
                f"(name={event.name!r}, event_date={event.event_date!r}, "
                f"promotion_id={event.promotion_id!r})"
            )
        return int(row[0])