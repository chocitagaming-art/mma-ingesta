from __future__ import annotations

from dataclasses import dataclass, replace

from psycopg2.extensions import connection as PgConnection

from ..models import FightRecord, FightStatsRecord, FightStatsRoundRecord
from ..upcoming_card import CardBout, StoredBout, assign_rows, one_key_per_pair


@dataclass(frozen=True)
class UpcomingFightRecord:
    event_id: int
    fighter_red_id: int | None
    fighter_blue_id: int | None
    fighter_red_name: str
    fighter_blue_name: str
    weight_class: str | None
    scheduled_rounds: int | None
    bout_order: int
    card_segment: str | None
    source: str
    source_id: str
    # Title-fight flag parsed from ufc.com's class text ("... Title Bout").
    # None means "unknown" and never overwrites a stored value (COALESCE);
    # the default keeps old constructions valid.
    is_title_fight: bool | None = None


def delete_upcoming_fights(connection: PgConnection, event_id: int, source: str) -> int:
    """Remove an event's previously-scraped bouts so re-runs reflect card changes.

    LEGACY: the daily upcoming reconciliation no longer deletes — it marks the
    bouts that dropped off the card as status='cancelled' instead (see
    cancel_missing_upcoming_fights), so a fight the user has already seen never
    vanishes. Kept for manual/one-off cleanups only.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM fights WHERE event_id = %s AND source = %s",
            (event_id, source),
        )
        return cursor.rowcount


def cancel_missing_upcoming_fights(
    connection: PgConnection, event_id: int, source: str, kept_fight_ids: list[int]
) -> int:
    """Mark this event's bouts that dropped off the latest scraped card as
    status='cancelled' (instead of deleting them, the old behaviour).

    ``kept_fight_ids`` are the row ids the current scrape just upserted — one
    per bout actually on the card, keyed by ufc.com's per-fight fmid, which
    names the fighter pairing — so every OTHER row of this (event, source) is a
    pairing no longer scheduled. Guards:
      - a bout that already has a result (winner/method) is never touched;
      - already-cancelled rows are skipped (no row churn on every run);
      - a cancelled bout that REAPPEARS is reactivated by upsert_upcoming_fight
        itself (its ON CONFLICT sets status back to NULL).
    Returns the number of rows flipped to cancelled.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fights
            SET status = 'cancelled', updated_at = NOW()
            WHERE event_id = %s AND source = %s
              AND winner_id IS NULL AND method IS NULL
              AND status IS DISTINCT FROM 'cancelled'
              AND NOT (id = ANY(%s))
            """,
            # Sentinel -1 keeps ANY() typed when the card parsed to zero bouts
            # (psycopg2 cannot adapt an empty list); no real row has id -1.
            (event_id, source, list(kept_fight_ids) or [-1]),
        )
        return cursor.rowcount


def count_active_upcoming_fights(
    connection: PgConnection, source: str, event_source_id: str
) -> int:
    """Count the bouts of the (source, source_id) event that are still live.

    Same WHERE as cancel_missing_upcoming_fights (minus the kept ids), i.e.
    exactly the rows a re-scrape could flip to 'cancelled'. upcoming_events
    compares it with the scraped card BEFORE touching the event: an empty or
    half-parsed ufc.com page must not cancel a whole card. The event is looked
    up by its ufc.com slug because its id is only known after
    upsert_event_meta, which the guard must not run. An event not in the DB
    yet has 0 live bouts.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*) FROM fights
            WHERE event_id = (
                SELECT e.id FROM events e WHERE e.source = %s AND e.source_id = %s
            )
              AND source = %s
              AND winner_id IS NULL AND method IS NULL
              AND status IS DISTINCT FROM 'cancelled'
            """,
            (source, event_source_id, source),
        )
        row = cursor.fetchone()
        return int(row[0]) if row else 0


def reconcile_upcoming_card(
    connection: PgConnection, event_id: int, source: str, card: list[UpcomingFightRecord]
) -> tuple[list[UpcomingFightRecord], dict[str, int]]:
    """Put every stored bout of the event under the key its pair has on the
    incoming card, so each following upsert_upcoming_fight lands on the row of
    its own pair or on none. To be called once per card, before any upsert and
    in the same transaction.

    Why this is needed: upcoming bouts are keyed by (source, source_id), where
    source_id is ufc.com's per-fight fmid, which is NOT stable across scrapes
    (event 1060: a drifted fmid left a phantom 'cancelled' twin next to the
    active row). The logical identity of a bout is its (event, pair). Which row
    is whose is decided by upcoming_card.assign_rows for the whole card at
    once [i5]; this function only reads the rows and moves the keys:

      - a key on a row that is not its owner is released ('<key>~<id>', unique
        by id). That row keeps its pair, its odds and everything that hangs
        from its id, and cancel_missing_upcoming_fights cancels it if it is off
        the card and has no result;
      - keys move in two steps (release, then assign), so two bouts that swap
        keys never break the UNIQUE (source, source_id).

    A key held by a row of ANOTHER event is never taken nor touched: here the
    bout goes under '<key>@<event_id>' instead, the same one on every pass.
    A pair listed twice under two keys gets a single one, so it keeps one row.

    Returns the card with its final keys, and {key: other event's id} for those
    conflicts, for the caller to report.
    """
    if not card:
        return [], {}
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, event_id, source_id, fighter_red_id, fighter_blue_id,
                   fighter_red_name, fighter_blue_name,
                   COALESCE(status, '') = 'cancelled',
                   winner_id IS NOT NULL OR method IS NOT NULL
            FROM fights
            WHERE source = %s AND (event_id = %s OR source_id = ANY(%s))
            ORDER BY id
            FOR UPDATE
            """,
            (source, event_id, [fight.source_id for fight in card]),
        )
        rows, foreign = [], {}
        for row in cursor.fetchall():
            if row[1] != event_id:
                foreign[row[2]] = row[1]
                continue
            rows.append(
                StoredBout(
                    id=row[0], key=row[2], red_id=row[3], blue_id=row[4],
                    red_name=row[5], blue_name=row[6],
                    cancelled=bool(row[7]), decided=bool(row[8]),
                )
            )
        card = [
            replace(fight, source_id=f"{fight.source_id}@{event_id}")
            if fight.source_id in foreign
            else fight
            for fight in card
        ]
        bouts = [
            CardBout(
                key=fight.source_id,
                red_id=fight.fighter_red_id, blue_id=fight.fighter_blue_id,
                red_name=fight.fighter_red_name, blue_name=fight.fighter_blue_name,
            )
            for fight in card
        ]
        keys = one_key_per_pair(bouts)
        card = [replace(fight, source_id=key) for fight, key in zip(card, keys, strict=True)]
        owners = assign_rows(
            rows, [replace(bout, key=key) for bout, key in zip(bouts, keys, strict=True)]
        )
        new_key = {row_id: key for key, row_id in owners.items()}
        wanted = {fight.source_id for fight in card}
        # Every key about to move leaves its row first...
        for row in rows:
            if row.key != new_key.get(row.id, row.key) or (
                row.key in wanted and row.id not in new_key
            ):
                _set_fight_key(cursor, row.id, f"{row.key}~{row.id}")
        # ... and only then takes its place.
        for row in rows:
            if row.key != new_key.get(row.id, row.key):
                _set_fight_key(cursor, row.id, new_key[row.id])
    return card, foreign


def _set_fight_key(cursor, fight_id: int, source_id: str) -> None:
    cursor.execute(
        "UPDATE fights SET source_id = %s, updated_at = NOW() WHERE id = %s",
        (source_id, fight_id),
    )


def _same_corner_sql(stored: str, incoming: str) -> str:
    """SQL (inside upsert_upcoming_fight's conflict branch) that is TRUE when
    the stored corner `stored` ('red'/'blue') provably holds the same fighter
    as the incoming corner `incoming`: both ids known and equal or, with an id
    missing on either side, the same ufc.com name (lower(), never 'TBD').
    NULL/FALSE otherwise; inside a CASE WHEN both read as "not the same"."""
    s_id, s_name = f"fights.fighter_{stored}_id", f"fights.fighter_{stored}_name"
    i_id, i_name = f"EXCLUDED.fighter_{incoming}_id", f"EXCLUDED.fighter_{incoming}_name"
    return (
        f"(CASE WHEN {s_id} IS NOT NULL AND {i_id} IS NOT NULL THEN {s_id} = {i_id}"
        f" ELSE {i_name} <> 'TBD' AND lower({s_name}) = lower({i_name}) END)"
    )


# [i5] The stored pair is the incoming one, corner for corner / swapped.
_SAME_PAIR_STRAIGHT = (
    f"({_same_corner_sql('red', 'red')} AND {_same_corner_sql('blue', 'blue')})"
)
_SAME_PAIR_SWAPPED = (
    f"({_same_corner_sql('red', 'blue')} AND {_same_corner_sql('blue', 'red')})"
)
# [i5] The stored row has a result, so it keeps its corners. Without any link
# the names are all it has: the card still corrects their order or fills a TBD,
# but never writes another pair, nor a TBD, over them.
_PAIR_FROZEN = f"""(
    (fights.winner_id IS NOT NULL OR fights.method IS NOT NULL)
    AND (
        fights.fighter_red_id IS NOT NULL OR fights.fighter_blue_id IS NOT NULL
        OR (
            ({_SAME_PAIR_STRAIGHT} OR {_SAME_PAIR_SWAPPED}) IS NOT TRUE
            AND (
                (fights.fighter_red_name <> 'TBD' AND fights.fighter_blue_name <> 'TBD')
                OR EXCLUDED.fighter_red_name = 'TBD' OR EXCLUDED.fighter_blue_name = 'TBD'
            )
        )
    )
)"""


def upsert_upcoming_fight(connection: PgConnection, fight: UpcomingFightRecord) -> int:
    """Insert an upcoming bout (no result yet: winner/method/end_* stay NULL).

    A bout present on the scraped card is by definition NOT cancelled, so the
    conflict branch resets status to NULL: a fight cancelled on a previous run
    that reappears on the card is reactivated here. is_title_fight follows the
    no-NULL-overwrite policy (COALESCE both on insert — the column is NOT NULL
    — and on update), and so do weight_class and card_segment. The corner ids
    keep a stored link through an unmatched (NULL) re-scrape only while the
    ufc.com name in that slot is unchanged; see the CASE comments. odds_red /
    odds_blue survive only while the incoming pair is provably the stored one
    (swapped with the corners when the card swaps them) and go to NULL on any
    doubt [i5]; this function never writes a new price.

    It writes on whatever row holds the key, so the card must go through
    reconcile_upcoming_card first. A key held by another event's row raises
    ValueError and leaves that row as it was.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO fights (
                event_id, fighter_red_id, fighter_blue_id, fighter_red_name,
                fighter_blue_name, weight_class, scheduled_rounds, bout_order,
                card_segment, is_title_fight, source, source_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, FALSE), %s, %s)
            ON CONFLICT (source, source_id)
            DO UPDATE SET
                -- Corners. ufc.com is the corner authority, so a RESOLVED
                -- incoming id always wins (substitutes and swaps follow the
                -- card). A NULL from the name matcher means "unknown", not
                -- "nobody": the stored id (a manual link, or link_upcoming's
                -- scoreboard link) survives only while the slot provably holds
                -- the same person, i.e. the same ufc.com name in the same
                -- corner, or in the other one (swap). A new name under the same
                -- fmid is a substitute and gets NULL, never the old id. TBD is
                -- a placeholder, never evidence. A swap only counts when the two
                -- incoming names differ, or one stored id would land in both
                -- corners. Every guard compares against the OTHER corner's
                -- incoming id, so no combination can break fights_red_ne_blue
                -- (that would roll back the whole event, every run).
                --
                -- A bout with a result keeps its stored PAIR (_PAIR_FROZEN), and
                -- its names with it (a finished bout relisted with the corners
                -- the other way round must not leave each name on the other
                -- fighter's id: backfill_results matches stats by these names).
                -- The one thing it still accepts is filling an EMPTY corner with
                -- a resolved id for the same slot name that is not the other
                -- corner and agrees with winner_id.
                --
                -- Bout 16352 (event 1091) lost both corners the morning after
                -- its fight because this branch used to write EXCLUDED blindly.
                fighter_red_id = CASE
                    WHEN {pair_frozen}
                        THEN CASE
                            WHEN fights.fighter_red_id IS NULL
                             AND EXCLUDED.fighter_red_id IS NOT NULL
                             AND EXCLUDED.fighter_red_id IS DISTINCT FROM fights.fighter_blue_id
                             AND lower(EXCLUDED.fighter_red_name) = lower(fights.fighter_red_name)
                             AND (fights.winner_id IS NULL
                                  OR fights.winner_id = fights.fighter_blue_id
                                  OR fights.winner_id = EXCLUDED.fighter_red_id)
                                THEN EXCLUDED.fighter_red_id
                            ELSE fights.fighter_red_id
                        END
                    WHEN EXCLUDED.fighter_red_id IS NOT NULL
                        THEN EXCLUDED.fighter_red_id
                    WHEN EXCLUDED.fighter_red_name = 'TBD'
                        THEN NULL
                    WHEN lower(EXCLUDED.fighter_red_name) = lower(fights.fighter_red_name)
                     AND fights.fighter_red_id IS DISTINCT FROM EXCLUDED.fighter_blue_id
                        THEN fights.fighter_red_id
                    WHEN lower(EXCLUDED.fighter_red_name) = lower(fights.fighter_blue_name)
                     AND lower(EXCLUDED.fighter_red_name) <> lower(EXCLUDED.fighter_blue_name)
                     AND fights.fighter_blue_id IS DISTINCT FROM EXCLUDED.fighter_blue_id
                        THEN fights.fighter_blue_id
                    ELSE NULL
                END,
                fighter_blue_id = CASE
                    WHEN {pair_frozen}
                        THEN CASE
                            WHEN fights.fighter_blue_id IS NULL
                             AND EXCLUDED.fighter_blue_id IS NOT NULL
                             AND EXCLUDED.fighter_blue_id IS DISTINCT FROM fights.fighter_red_id
                             AND lower(EXCLUDED.fighter_blue_name) = lower(fights.fighter_blue_name)
                             AND (fights.winner_id IS NULL
                                  OR fights.winner_id = fights.fighter_red_id
                                  OR fights.winner_id = EXCLUDED.fighter_blue_id)
                                THEN EXCLUDED.fighter_blue_id
                            ELSE fights.fighter_blue_id
                        END
                    WHEN EXCLUDED.fighter_blue_id IS NOT NULL
                        THEN EXCLUDED.fighter_blue_id
                    WHEN EXCLUDED.fighter_blue_name = 'TBD'
                        THEN NULL
                    WHEN lower(EXCLUDED.fighter_blue_name) = lower(fights.fighter_blue_name)
                     AND fights.fighter_blue_id IS DISTINCT FROM EXCLUDED.fighter_red_id
                        THEN fights.fighter_blue_id
                    WHEN lower(EXCLUDED.fighter_blue_name) = lower(fights.fighter_red_name)
                     AND lower(EXCLUDED.fighter_red_name) <> lower(EXCLUDED.fighter_blue_name)
                     AND fights.fighter_red_id IS DISTINCT FROM EXCLUDED.fighter_red_id
                        THEN fights.fighter_red_id
                    ELSE NULL
                END,
                fighter_red_name = CASE
                    WHEN {pair_frozen}
                        THEN fights.fighter_red_name
                    ELSE EXCLUDED.fighter_red_name
                END,
                fighter_blue_name = CASE
                    WHEN {pair_frozen}
                        THEN fights.fighter_blue_name
                    ELSE EXCLUDED.fighter_blue_name
                END,
                -- A missing class text or an unsplit "Fight Card" template
                -- (no segment headers) arrives as NULL: keep what we had.
                weight_class = COALESCE(EXCLUDED.weight_class, fights.weight_class),
                -- ufc.com publishes no round count: EXCLUDED.scheduled_rounds
                -- is only a GUESS (5 for bout 1 or a title, else 3). Writing it
                -- blindly re-stomped every morning the value that ESPN's
                -- scoreboard or a manual fix had put there (scheduled_rounds_espn,
                -- n-6: Garry-Amosov stored at 3, finished in R4). So the guess
                -- only decides when there is nothing better: nothing stored, the
                -- slot moved (new bout_order) or it just became a title bout
                -- (EXCLUDED.is_title_fight is COALESCE(arg, FALSE), so a NULL
                -- argument can never fake that). A fought bout keeps what it
                -- has (ufcstats owns it). fights.* is the STORED row here, so
                -- the order of the SET items does not matter.
                scheduled_rounds = CASE
                    WHEN fights.winner_id IS NOT NULL OR fights.method IS NOT NULL
                        THEN COALESCE(fights.scheduled_rounds, EXCLUDED.scheduled_rounds)
                    WHEN fights.scheduled_rounds IS NULL
                      OR EXCLUDED.bout_order IS DISTINCT FROM fights.bout_order
                      OR (EXCLUDED.is_title_fight AND NOT fights.is_title_fight)
                        THEN EXCLUDED.scheduled_rounds
                    ELSE fights.scheduled_rounds
                END,
                bout_order = EXCLUDED.bout_order,
                card_segment = COALESCE(EXCLUDED.card_segment, fights.card_segment),
                -- [i5] Odds belong to a PAIR, and to a CORNER of it. They
                -- are kept only while the incoming pair is PROVABLY the
                -- stored one; any doubt clears them until refresh-odds
                -- (daily, by name, only for fully linked bouts) prices the
                -- bout again (Codex 9-dic: an unresolved substitute used to
                -- keep the old prices for good, because every comparison
                -- with a NULL id was NULL, i.e. "no change").
                -- A stored corner is the same incoming corner when both ids
                -- are known and equal, or, with an id missing on either side,
                -- when the ufc.com name is the same (lower(), like the
                -- fighter_*_id CASE above, which keeps the stored link on
                -- exactly that evidence). TBD is never the same anybody.
                -- Same pair straight: prices stay. Same pair with the corners
                -- swapped: the ids follow the card (CASE above), so each price
                -- moves with its fighter (odds_red <-> odds_blue). Anything
                -- else (a substitute, resolved or not; a TBD slot filled; an
                -- unresolved respelling, which also loses its stored link):
                -- NULL. A fought bout is never touched.
                odds_red = CASE
                    WHEN fights.winner_id IS NOT NULL OR fights.method IS NOT NULL
                        THEN fights.odds_red
                    WHEN {same_pair_straight} THEN fights.odds_red
                    WHEN {same_pair_swapped} THEN fights.odds_blue
                    ELSE NULL
                END,
                odds_blue = CASE
                    WHEN fights.winner_id IS NOT NULL OR fights.method IS NOT NULL
                        THEN fights.odds_blue
                    WHEN {same_pair_straight} THEN fights.odds_blue
                    WHEN {same_pair_swapped} THEN fights.odds_red
                    ELSE NULL
                END,
                -- Not EXCLUDED.is_title_fight: that already went through the
                -- insert-side COALESCE(placeholder, FALSE), so a NULL argument
                -- would arrive as FALSE and stomp a stored TRUE. The raw
                -- argument is bound again (last parameter) so NULL really
                -- means "keep the current value".
                -- A FOUGHT bout keeps its flag [b-futuros]: from then on it is
                -- UFCStats' (backfill_results writes the one its bout label
                -- states), and ufc.com relists the card for a day or two with
                -- the same pre-fight class text, every morning.
                is_title_fight = CASE
                    WHEN fights.winner_id IS NOT NULL OR fights.method IS NOT NULL
                        THEN fights.is_title_fight
                    ELSE COALESCE(%s, fights.is_title_fight)
                END,
                status = NULL,
                updated_at = NOW()
            -- [i5] The key is global: never write on another event's bout.
            WHERE fights.event_id = EXCLUDED.event_id
            RETURNING id
            """.format(
                pair_frozen=_PAIR_FROZEN,
                same_pair_straight=_SAME_PAIR_STRAIGHT,
                same_pair_swapped=_SAME_PAIR_SWAPPED,
            ),
            (
                fight.event_id,
                fight.fighter_red_id,
                fight.fighter_blue_id,
                fight.fighter_red_name,
                fight.fighter_blue_name,
                fight.weight_class,
                fight.scheduled_rounds,
                fight.bout_order,
                fight.card_segment,
                fight.is_title_fight,
                fight.source,
                fight.source_id,
                fight.is_title_fight,
            ),
        )
        row = cursor.fetchone()
        if row is None:
            raise ValueError(
                f"bout key {fight.source_id!r} belongs to a fight of another event "
                f"(not {fight.event_id}); nothing written"
            )
        return int(row[0])


def update_fight_scheduled_rounds(connection: PgConnection, fight_id: int, rounds: int) -> bool:
    """Store the scheduled rounds a fight-details page states ("Time format").

    That page is the truth for a fought bout, so it overwrites any guess; the
    IS DISTINCT FROM guard makes it a no-op (and False) when already right.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fights SET scheduled_rounds = %s, updated_at = NOW()
             WHERE id = %s AND scheduled_rounds IS DISTINCT FROM %s
            RETURNING id
            """,
            (rounds, fight_id, rounds),
        )
        return bool(cursor.rowcount)


def upsert_fight(connection: PgConnection, fight: FightRecord) -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO fights (
                event_id, fighter_red_id, fighter_blue_id, weight_class, weight_grams,
                scheduled_rounds, winner_id, method, end_round, end_time, odds_red,
                odds_blue, is_title_fight, source, source_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, FALSE), %s, %s)
            ON CONFLICT (source, source_id)
            DO UPDATE SET
                event_id = EXCLUDED.event_id,
                -- CORNERS: ufcstats does not publish them. It lists the winner
                -- first, so anything derived from its row order is a result leak
                -- (that is how all 232 bouts of 2026 ended up as red-corner wins).
                -- The real corner comes from ufc.com, and once a corner is stored
                -- it is not this pass's business to change it -- the same spirit as
                -- the #20 no-NULL-overwrite policy below, applied to an ordering
                -- instead of a value. A genuinely different pairing (a corrected
                -- bout) DOES update; the same two fighters in the other order do not.
                -- NOTE: no per-cent sign in this comment on purpose -- psycopg2
                -- reads it as a parameter marker even inside SQL comments.
                fighter_red_id = CASE
                    WHEN EXCLUDED.fighter_red_id = fights.fighter_blue_id
                     AND EXCLUDED.fighter_blue_id = fights.fighter_red_id
                    THEN fights.fighter_red_id
                    ELSE EXCLUDED.fighter_red_id
                END,
                fighter_blue_id = CASE
                    WHEN EXCLUDED.fighter_red_id = fights.fighter_blue_id
                     AND EXCLUDED.fighter_blue_id = fights.fighter_red_id
                    THEN fights.fighter_blue_id
                    ELSE EXCLUDED.fighter_blue_id
                END,
                -- weight_class/scheduled_rounds come from markup that can drift
                -- (weight cell unparsed -> NULL) or from inference: the #20
                -- no-NULL-overwrite policy applies to them too, so a re-scrape
                -- that resolves nothing never wipes a stored value.
                weight_class = COALESCE(EXCLUDED.weight_class, fights.weight_class),
                scheduled_rounds = COALESCE(EXCLUDED.scheduled_rounds, fights.scheduled_rounds),
                -- Result / separately-enriched columns: a re-scrape that no longer
                -- resolves these (HTML changed, or odds/weight come from other
                -- sources and arrive NULL here) must never wipe a stored value (#20).
                winner_id = COALESCE(EXCLUDED.winner_id, fights.winner_id),
                method = COALESCE(EXCLUDED.method, fights.method),
                end_round = COALESCE(EXCLUDED.end_round, fights.end_round),
                end_time = COALESCE(EXCLUDED.end_time, fights.end_time),
                weight_grams = COALESCE(EXCLUDED.weight_grams, fights.weight_grams),
                odds_red = COALESCE(EXCLUDED.odds_red, fights.odds_red),
                odds_blue = COALESCE(EXCLUDED.odds_blue, fights.odds_blue),
                -- Not EXCLUDED.is_title_fight: that already went through the
                -- insert-side COALESCE(placeholder, FALSE), so a NULL argument
                -- would arrive as FALSE and stomp a stored TRUE. The raw
                -- argument is re-bound so NULL really means "keep the stored
                -- value" (same policy as upsert_upcoming_fight).
                is_title_fight = COALESCE(%s, fights.is_title_fight),
                updated_at = NOW()
            RETURNING id
            """,
            (
                fight.event_id,
                fight.fighter_red_id,
                fight.fighter_blue_id,
                fight.weight_class,
                fight.weight_grams,
                fight.scheduled_rounds,
                fight.winner_id,
                fight.method,
                fight.end_round,
                fight.end_time,
                fight.odds_red,
                fight.odds_blue,
                fight.is_title_fight,
                fight.source,
                fight.source_id,
                fight.is_title_fight,
            ),
        )
        return int(cursor.fetchone()[0])


def upsert_fight_stats(connection: PgConnection, stats: FightStatsRecord) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO fight_stats (
                fight_id, fighter_id, sig_strikes_landed, sig_strikes_attempted,
                takedowns_landed, takedowns_attempted, submission_attempts,
                control_time_seconds, knockdowns,
                sig_str_head_landed, sig_str_head_attempted,
                sig_str_body_landed, sig_str_body_attempted,
                sig_str_leg_landed, sig_str_leg_attempted,
                sig_str_distance_landed, sig_str_distance_attempted,
                sig_str_clinch_landed, sig_str_clinch_attempted,
                sig_str_ground_landed, sig_str_ground_attempted
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (fight_id, fighter_id)
            DO UPDATE SET
                sig_strikes_landed = EXCLUDED.sig_strikes_landed,
                sig_strikes_attempted = EXCLUDED.sig_strikes_attempted,
                takedowns_landed = EXCLUDED.takedowns_landed,
                takedowns_attempted = EXCLUDED.takedowns_attempted,
                submission_attempts = EXCLUDED.submission_attempts,
                control_time_seconds = EXCLUDED.control_time_seconds,
                knockdowns = EXCLUDED.knockdowns,
                sig_str_head_landed = EXCLUDED.sig_str_head_landed,
                sig_str_head_attempted = EXCLUDED.sig_str_head_attempted,
                sig_str_body_landed = EXCLUDED.sig_str_body_landed,
                sig_str_body_attempted = EXCLUDED.sig_str_body_attempted,
                sig_str_leg_landed = EXCLUDED.sig_str_leg_landed,
                sig_str_leg_attempted = EXCLUDED.sig_str_leg_attempted,
                sig_str_distance_landed = EXCLUDED.sig_str_distance_landed,
                sig_str_distance_attempted = EXCLUDED.sig_str_distance_attempted,
                sig_str_clinch_landed = EXCLUDED.sig_str_clinch_landed,
                sig_str_clinch_attempted = EXCLUDED.sig_str_clinch_attempted,
                sig_str_ground_landed = EXCLUDED.sig_str_ground_landed,
                sig_str_ground_attempted = EXCLUDED.sig_str_ground_attempted
            """,
            (
                stats.fight_id,
                stats.fighter_id,
                stats.sig_strikes_landed,
                stats.sig_strikes_attempted,
                stats.takedowns_landed,
                stats.takedowns_attempted,
                stats.submission_attempts,
                stats.control_time_seconds,
                stats.knockdowns,
                stats.sig_str_head_landed,
                stats.sig_str_head_attempted,
                stats.sig_str_body_landed,
                stats.sig_str_body_attempted,
                stats.sig_str_leg_landed,
                stats.sig_str_leg_attempted,
                stats.sig_str_distance_landed,
                stats.sig_str_distance_attempted,
                stats.sig_str_clinch_landed,
                stats.sig_str_clinch_attempted,
                stats.sig_str_ground_landed,
                stats.sig_str_ground_attempted,
            ),
        )


def upsert_fight_stats_rounds(connection: PgConnection, stats: FightStatsRoundRecord) -> None:
    """Upsert one fighter's stats for one round (migration 012 / BE4).

    COALESCE on the conflict branch: a re-scrape that fails to parse a metric
    (NULL) never wipes a stored value, mirroring the no-NULL-overwrite policy
    of the fights result columns.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO fight_stats_rounds (
                fight_id, fighter_id, round, sig_strikes_landed,
                sig_strikes_attempted, takedowns_landed, takedowns_attempted,
                submission_attempts, control_time_seconds, knockdowns
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (fight_id, fighter_id, round)
            DO UPDATE SET
                sig_strikes_landed = COALESCE(EXCLUDED.sig_strikes_landed, fight_stats_rounds.sig_strikes_landed),
                sig_strikes_attempted = COALESCE(EXCLUDED.sig_strikes_attempted, fight_stats_rounds.sig_strikes_attempted),
                takedowns_landed = COALESCE(EXCLUDED.takedowns_landed, fight_stats_rounds.takedowns_landed),
                takedowns_attempted = COALESCE(EXCLUDED.takedowns_attempted, fight_stats_rounds.takedowns_attempted),
                submission_attempts = COALESCE(EXCLUDED.submission_attempts, fight_stats_rounds.submission_attempts),
                control_time_seconds = COALESCE(EXCLUDED.control_time_seconds, fight_stats_rounds.control_time_seconds),
                knockdowns = COALESCE(EXCLUDED.knockdowns, fight_stats_rounds.knockdowns)
            """,
            (
                stats.fight_id,
                stats.fighter_id,
                stats.round,
                stats.sig_strikes_landed,
                stats.sig_strikes_attempted,
                stats.takedowns_landed,
                stats.takedowns_attempted,
                stats.submission_attempts,
                stats.control_time_seconds,
                stats.knockdowns,
            ),
        )


def set_fight_title_flag(
    connection: PgConnection, source: str, source_id: str, is_title_fight: bool
) -> bool:
    """Set is_title_fight on an ALREADY-STORED fight, keyed by (source, source_id).

    Backfill helper (backfill_title_fights): the results scraper historically
    never captured the title flag, so every ufcstats fight sat at the default
    FALSE. Only writes when the value actually changes (IS DISTINCT FROM), so a
    re-run is a no-op and the sweep never churns rows. NEVER inserts — a
    source_id absent from the table simply matches nothing. Returns True if a
    row changed.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fights
            SET is_title_fight = %s, updated_at = NOW()
            WHERE source = %s AND source_id = %s
              AND is_title_fight IS DISTINCT FROM %s
            """,
            (is_title_fight, source, source_id, is_title_fight),
        )
        return cursor.rowcount > 0


def fights_have_bout_label(connection: PgConnection) -> bool:
    """True once migration 036 (fights.bout_label) is applied.

    Asked before writing the label so an un-migrated database skips it instead
    of raising: a failed UPDATE would abort the whole transaction, i.e. the
    results and stats of the velada filled in the same pass.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1 FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = %s AND column_name = %s
            """,
            ("fights", "bout_label"),
        )
        return cursor.fetchone() is not None


def update_fight_bout_label(connection: PgConnection, fight_id: int, label: str) -> bool:
    """Store UFCStats' bout label (migration 036). No-op (False) when unchanged."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fights SET bout_label = %s, updated_at = NOW()
             WHERE id = %s AND bout_label IS DISTINCT FROM %s
            RETURNING id
            """,
            (label, fight_id, label),
        )
        return bool(cursor.rowcount)


def raise_fight_title_flag(connection: PgConnection, fight_id: int) -> bool:
    """Raise is_title_fight to TRUE on one fight by id; never lowers it.

    Used by backfill_results when UFCStats' label states a UFC belt. The
    owner's rule [e-title-fix]: UFCStats may PUT a title, never TAKE it away
    (ufc.com > UFCStats), so there is deliberately no writer that sets FALSE.
    No-op (False) when the flag is already TRUE.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fights SET is_title_fight = TRUE, updated_at = NOW()
             WHERE id = %s AND is_title_fight IS NOT TRUE
            RETURNING id
            """,
            (fight_id,),
        )
        return bool(cursor.rowcount)


def title_flag_would_rise(connection: PgConnection, fight_id: int) -> bool:
    """Dry-run twin of raise_fight_title_flag: True if it would change the row.

    Read-only (a SELECT), so a --dry-run can report the flags it would raise
    [codex-c8] without writing anything.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1 FROM fights
             WHERE id = %s AND is_title_fight IS NOT TRUE
             LIMIT 1
            """,
            (fight_id,),
        )
        return cursor.fetchone() is not None


def title_flag_would_change(
    connection: PgConnection, source: str, source_id: str, is_title_fight: bool
) -> bool:
    """Dry-run twin of set_fight_title_flag: True if the UPDATE would change a row."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1 FROM fights
            WHERE source = %s AND source_id = %s
              AND is_title_fight IS DISTINCT FROM %s
            LIMIT 1
            """,
            (source, source_id, is_title_fight),
        )
        return cursor.fetchone() is not None


def find_fight_id_by_fighters(
    connection: PgConnection, event_id: int, fighter_a_id: int, fighter_b_id: int
) -> int | None:
    """Fight row of this event pairing these two fighters, either corner order.

    Used by the ESPN live-results updater (BE1), which resolves fighters by
    ESPN athlete id / name and therefore cannot key on (source, source_id).
    A cancelled twin of the pair never hides the active row [i5].
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id
            FROM fights
            WHERE event_id = %s
              AND (
                (fighter_red_id = %s AND fighter_blue_id = %s)
                OR (fighter_red_id = %s AND fighter_blue_id = %s)
              )
            ORDER BY (status IS DISTINCT FROM 'cancelled') DESC, id
            LIMIT 1
            """,
            (event_id, fighter_a_id, fighter_b_id, fighter_b_id, fighter_a_id),
        )
        row = cursor.fetchone()
        return int(row[0]) if row else None


def fill_fight_result(
    connection: PgConnection,
    fight_id: int,
    winner_id: int | None,
    method: str | None,
    end_round: int | None,
    end_time: str | None,
) -> bool:
    """Fill ONLY the still-NULL result columns of a fight (BE1, casi-en-vivo).

    COALESCE(column, %s): the STORED value always wins, so ESPN's provisional
    result can never stomp data already written by ufcstats (better quality).
    The WHERE guard skips the row entirely when nothing would be filled
    (no churn on every 10-minute poll). Returns True if the row changed.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fights
            SET winner_id = COALESCE(winner_id, %s),
                method = COALESCE(method, %s),
                end_round = COALESCE(end_round, %s),
                end_time = COALESCE(end_time, %s),
                updated_at = NOW()
            WHERE id = %s
              AND (
                (winner_id IS NULL AND %s IS NOT NULL)
                OR (method IS NULL AND %s IS NOT NULL)
                OR (end_round IS NULL AND %s IS NOT NULL)
                OR (end_time IS NULL AND %s IS NOT NULL)
              )
            """,
            (
                winner_id, method, end_round, end_time, fight_id,
                winner_id, method, end_round, end_time,
            ),
        )
        return cursor.rowcount > 0


def list_fights_for_winner_repair(connection: PgConnection) -> list[tuple[int, str]]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, source_id
            FROM fights
            WHERE source = 'ufcstats'
            ORDER BY id ASC
            """
        )
        return [(int(row[0]), str(row[1])) for row in cursor.fetchall()]


def update_fight_winner(connection: PgConnection, fight_id: int, winner_id: int | None) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fights
            SET winner_id = %s,
                updated_at = NOW()
            WHERE id = %s
            """,
            (winner_id, fight_id),
        )


def get_fight_corner_assignment(connection: PgConnection, fight_id: int) -> tuple[int, int]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT fighter_red_id, fighter_blue_id
            FROM fights
            WHERE id = %s
            """,
            (fight_id,),
        )
        row = cursor.fetchone()
        return int(row[0]), int(row[1])


def swap_fight_corners(connection: PgConnection, fight_id: int) -> None:
    """Swap one bout's corners. NO CALLER, AND THAT IS DELIBERATE -- read this first.

    `repair_fight_winners` used to call this to make the stored row agree with the
    ufcstats detail page. But ufcstats renders the WINNER first, so every such swap
    dragged the result into the corner assignment: all 232 bouts of 2026 imported that
    way came out as red-corner wins, against a 44.7-52.3 per cent range in every other
    year, and the target leaked straight into the red-minus-blue features. Repaired by
    hand on 2026-08-22 (103 rows plus 147 judge scorecards).

    THE RULE: no ufcstats code path may set or change a corner. The real corner comes
    from ufc.com, the only source that publishes it; historical backfill orders corners
    by ascending fighter source_id, which is blind to the result. The winner is resolved
    by fighter identity, so nothing needs to swap.

    Kept for a deliberate one-off repair against a source that DOES know the corner.
    If you are about to call it from a ufcstats path, you are re-opening the bug.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fights
            SET fighter_red_id = fighter_blue_id,
                fighter_blue_id = fighter_red_id,
                updated_at = NOW()
            WHERE id = %s
            """,
            (fight_id,),
        )
