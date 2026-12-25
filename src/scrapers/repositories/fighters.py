from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date

from psycopg2.extensions import connection as PgConnection

from ..models import FighterRecord


@dataclass(frozen=True)
class FighterMatchRecord:
    id: int
    name: str
    nickname: str | None
    nationality: str | None
    birth_date: date | None
    height_cm: float | None
    reach_cm: float | None
    weight_grams: int | None
    stance: str | None


def upsert_fighter(connection: PgConnection, fighter: FighterRecord) -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO fighters (
                name, nickname, headshot_url, nationality, birth_date, height_cm, reach_cm, stance,
                weight_grams, wins, losses, draws, source, source_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (source, source_id)
            DO UPDATE SET
                name = EXCLUDED.name,
                nickname = EXCLUDED.nickname,
                headshot_url = EXCLUDED.headshot_url,
                nationality = EXCLUDED.nationality,
                birth_date = EXCLUDED.birth_date,
                height_cm = EXCLUDED.height_cm,
                reach_cm = EXCLUDED.reach_cm,
                stance = EXCLUDED.stance,
                weight_grams = EXCLUDED.weight_grams,
                wins = EXCLUDED.wins,
                losses = EXCLUDED.losses,
                draws = EXCLUDED.draws,
                updated_at = NOW()
            RETURNING id
            """,
            (
                fighter.name,
                fighter.nickname,
                fighter.headshot_url,
                fighter.nationality,
                fighter.birth_date,
                fighter.height_cm,
                fighter.reach_cm,
                fighter.stance,
                fighter.weight_grams,
                fighter.wins,
                fighter.losses,
                fighter.draws,
                fighter.source,
                fighter.source_id,
            ),
        )
        return int(cursor.fetchone()[0])


def get_fighter_id_by_source(connection: PgConnection, source: str, source_id: str) -> int | None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT id FROM fighters WHERE source = %s AND source_id = %s",
            (source, source_id),
        )
        row = cursor.fetchone()
        return int(row[0]) if row else None


def get_fighter_id_by_espn_id(connection: PgConnection, espn_id: str) -> int | None:
    """La ficha de un atleta de ESPN, MIRE DONDE MIRE que guarde su id.

    Un mismo luchador puede tener su id de ESPN en dos sitios segun quien
    creara la fila: los que entraron por ESPN lo llevan en
    ``(source='espn', source_id=...)``, y los que entraron por ufcstats lo
    llevan en la columna ``espn_id``, rellenada despues por el enriquecimiento.

    :func:`get_fighter_id_by_source` solo mira el primero, y eso creo un
    duplicado real el 2-ago-2026: la ficha buena de Michael Page (id 6866, con
    foto, historial y ``espn_id='3022067'``) es ``source='ufcstats'``, asi que
    una busqueda por (espn, 3022067) no la encontraba y se inserto una segunda
    ficha con los mismos datos. El dano no fue tener dos filas: fue que
    ``_add_to_index`` QUEMA una clave de nombre cuando dos ids la comparten, de
    modo que 'michael page' dejo de resolver **en todo el proyecto**.

    Se prefiere la fila nativa de ESPN cuando existen las dos, y entre varias
    con la misma ``espn_id`` la de id mas bajo, que es la mas antigua y por
    tanto la que arrastra el historial.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id FROM fighters
             WHERE (source = 'espn' AND source_id = %(espn_id)s)
                OR espn_id = %(espn_id)s
             ORDER BY (source = 'espn' AND source_id = %(espn_id)s) DESC, id
             LIMIT 1
            """,
            {"espn_id": espn_id},
        )
        row = cursor.fetchone()
        return int(row[0]) if row else None


def get_all_fighters(connection: PgConnection) -> list[FighterMatchRecord]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, name, nickname, nationality, birth_date, height_cm, reach_cm, weight_grams, stance
            FROM fighters
            """
        )
        rows = cursor.fetchall()
    return [
        FighterMatchRecord(
            id=int(row[0]),
            name=row[1],
            nickname=row[2],
            nationality=row[3],
            birth_date=row[4],
            height_cm=float(row[5]) if row[5] is not None else None,
            reach_cm=float(row[6]) if row[6] is not None else None,
            weight_grams=int(row[7]) if row[7] is not None else None,
            stance=row[8],
        )
        for row in rows
    ]


def update_fighter_enrichment(
    connection: PgConnection,
    fighter_id: int,
    *,
    nickname: str | None = None,
    headshot_url: str | None = None,
    nationality: str | None = None,
    birth_date: date | None = None,
    height_cm: float | None = None,
    reach_cm: float | None = None,
    weight_grams: int | None = None,
    stance: str | None = None,
    full_body_url: str | None = None,
    leg_reach_cm: float | None = None,
    trains_at: str | None = None,
    birth_place: str | None = None,
    octagon_debut: date | None = None,
) -> bool:
    """Fill ONLY empty columns (COALESCE keeps existing data; a NULL argument can
    never overwrite a populated value). Returns True if a row was updated."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fighters
            SET
                nickname = COALESCE(NULLIF(nickname, ''), %s),
                headshot_url = COALESCE(NULLIF(headshot_url, ''), %s),
                nationality = COALESCE(NULLIF(nationality, ''), %s),
                birth_date = COALESCE(birth_date, %s),
                height_cm = COALESCE(height_cm, %s),
                reach_cm = COALESCE(reach_cm, %s),
                weight_grams = COALESCE(weight_grams, %s),
                stance = COALESCE(NULLIF(stance, ''), %s),
                full_body_url = COALESCE(NULLIF(full_body_url, ''), %s),
                leg_reach_cm = COALESCE(leg_reach_cm, %s),
                trains_at = COALESCE(NULLIF(trains_at, ''), %s),
                birth_place = COALESCE(NULLIF(birth_place, ''), %s),
                octagon_debut = COALESCE(octagon_debut, %s),
                updated_at = NOW()
            WHERE id = %s
              AND (
                (NULLIF(nickname, '') IS NULL AND %s IS NOT NULL)
                OR (NULLIF(headshot_url, '') IS NULL AND %s IS NOT NULL)
                OR (NULLIF(nationality, '') IS NULL AND %s IS NOT NULL)
                OR (birth_date IS NULL AND %s IS NOT NULL)
                OR (height_cm IS NULL AND %s IS NOT NULL)
                OR (reach_cm IS NULL AND %s IS NOT NULL)
                OR (weight_grams IS NULL AND %s IS NOT NULL)
                OR (NULLIF(stance, '') IS NULL AND %s IS NOT NULL)
                OR (NULLIF(full_body_url, '') IS NULL AND %s IS NOT NULL)
                OR (leg_reach_cm IS NULL AND %s IS NOT NULL)
                OR (NULLIF(trains_at, '') IS NULL AND %s IS NOT NULL)
                OR (NULLIF(birth_place, '') IS NULL AND %s IS NOT NULL)
                OR (octagon_debut IS NULL AND %s IS NOT NULL)
              )
            """,
            (
                nickname,
                headshot_url,
                nationality,
                birth_date,
                height_cm,
                reach_cm,
                weight_grams,
                stance,
                full_body_url,
                leg_reach_cm,
                trains_at,
                birth_place,
                octagon_debut,
                fighter_id,
                nickname,
                headshot_url,
                nationality,
                birth_date,
                height_cm,
                reach_cm,
                weight_grams,
                stance,
                full_body_url,
                leg_reach_cm,
                trains_at,
                birth_place,
                octagon_debut,
            ),
        )
        return cursor.rowcount > 0


def update_fighter_facts(
    connection: PgConnection,
    fighter_id: int,
    *,
    facts: list[str] | None = None,
    qa: list[dict[str, str]] | None = None,
) -> bool:
    """Store the Spanish-translated Fighter Facts / Q&A (JSONB, migration 015).

    Additive-only like update_fighter_enrichment, but for JSONB (no NULLIF):
    COALESCE(column, %s::jsonb) keeps whatever is already stored, so a fighter
    is NEVER re-translated once populated. Empty lists are treated as NULL and
    never written. Returns True if a row was updated.
    """
    facts_json = json.dumps(facts, ensure_ascii=False) if facts else None
    qa_json = json.dumps(qa, ensure_ascii=False) if qa else None
    if facts_json is None and qa_json is None:
        return False
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fighters
            SET
                fighter_facts = COALESCE(fighter_facts, %s::jsonb),
                fighter_qa = COALESCE(fighter_qa, %s::jsonb),
                updated_at = NOW()
            WHERE id = %s
              AND (
                (fighter_facts IS NULL AND %s::jsonb IS NOT NULL)
                OR (fighter_qa IS NULL AND %s::jsonb IS NOT NULL)
              )
            """,
            (facts_json, qa_json, fighter_id, facts_json, qa_json),
        )
        return cursor.rowcount > 0


def set_fighter_espn_id(connection: PgConnection, fighter_id: int, espn_id: str) -> bool:
    """Store the resolved ESPN athlete id (migration 016). Additive-only: an
    already-populated espn_id is never overwritten. The partial UNIQUE index
    (fighters_espn_id_key) rejects attaching one athlete to two DB rows — the
    caller must handle psycopg2.errors.UniqueViolation (rollback + skip).
    Returns True if a row was updated."""
    if not espn_id:
        return False
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fighters
            SET espn_id = %s, updated_at = NOW()
            WHERE id = %s AND espn_id IS NULL
            """,
            (espn_id, fighter_id),
        )
        return cursor.rowcount > 0


def update_fighter_standing_photo(
    connection: PgConnection,
    fighter_id: int,
    standing_body_url: str | None,
) -> bool:
    """Store the ufc.com standing full-body photo (migration 009).

    Unlike update_fighter_enrichment, the NEW value WINS: UFC refreshes this
    photo after every fight, so the freshest scraped URL is authoritative and
    replaces whatever is stored. Two guards remain: a NULL/empty new value
    never wipes an existing one (early return, no SQL), and an identical value
    skips the row churn (IS DISTINCT FROM). Returns True if a row was updated.
    """
    if not standing_body_url:
        return False
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fighters
            SET standing_body_url = %s, updated_at = NOW()
            WHERE id = %s
              AND standing_body_url IS DISTINCT FROM %s
            """,
            (standing_body_url, fighter_id, standing_body_url),
        )
        return cursor.rowcount > 0


def update_fighter_standing_variant(
    connection: PgConnection,
    fighter_id: int,
    standing_body_url: str,
    direction: str,
) -> bool:
    """Store the directional standing photo (migration 019, F1 Tanda 4).

    direction is 'L' or 'R' (the token embedded in the ufc.com card URL, which
    encodes the corner the fighter fought in: red -> _L_, blue -> _R_). Writes
    standing_body_url_l for 'L' and standing_body_url_r for 'R'.

    Unlike update_fighter_standing_photo (legacy column, new-value-wins), this is
    FIRST-WRITER-WINS PER DIRECTION: it only fills the column while it is NULL
    (WHERE ... IS NULL). Callers sweep events newest-first, so the first URL seen
    for a direction is the freshest one — and re-running only fills the gaps
    (idempotent), which is exactly what the coverage cron needs. Returns True if
    a row was updated.
    """
    if not standing_body_url or direction not in ("L", "R"):
        return False
    column = "standing_body_url_l" if direction == "L" else "standing_body_url_r"
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            UPDATE fighters
            SET {column} = %s, updated_at = NOW()
            WHERE id = %s
              AND {column} IS NULL
            """,
            (standing_body_url, fighter_id),
        )
        return cursor.rowcount > 0


def update_fighter_record(
    connection: PgConnection,
    fighter_id: int,
    *,
    wins: int,
    losses: int,
    draws: int,
) -> bool:
    """Fill a fighter's W-L-D only when the stored record is empty (0-0-0 / NULL).

    Never overwrites an already-populated record, and never writes an all-zero
    record (which would be a no-op anyway). Returns True if a row was updated.
    """
    if wins == 0 and losses == 0 and draws == 0:
        return False
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fighters
            SET wins = %s, losses = %s, draws = %s, updated_at = NOW()
            WHERE id = %s
              AND COALESCE(wins, 0) = 0
              AND COALESCE(losses, 0) = 0
              AND COALESCE(draws, 0) = 0
            """,
            (wins, losses, draws, fighter_id),
        )
        return cursor.rowcount > 0


def bump_fighter_record(
    connection: PgConnection,
    fighter_id: int,
    *,
    wins: int,
    losses: int,
    draws: int,
) -> bool:
    """Refresh a fighter's stored W-L-D to a fresher authoritative record (ESPN
    'overall' = total career), but ONLY when the incoming record has MORE total
    bouts than the stored one.

    Unlike update_fighter_record (fill 0-0-0 only), this UPDATES a populated
    record to reflect fights that were sealed after the last roster scrape (the
    stored W-L-D is never incremented on result-seal, so it freezes). It is
    strictly MONOTONIC on the bout count: it never lowers wins+losses+draws, so a
    transient bad read or a homonym mismatch (fewer total bouts) can never regress
    a record, and a fighter with a gap in our data (prospect ESPN can't resolve)
    is left untouched rather than shrunk. Fills 0-0-0 too (any positive total
    beats zero). Returns True if a row was updated.

    NO COMPONENT EVER DROPS (review 15-dic-2026): wins, losses and draws must each
    be >= the stored ones, not just the total. The total alone let ESPN 5-2-0
    overwrite a stored 6-0-0 (7 > 6, a real win erased), and let a write planned
    from a stale read erase a loss another process had stored in between. The
    check is in the WHERE clause, so it judges the row as it is at write time.
    The only door that may lower a component is set_fighter_record_corrected
    (record_correcciones, by exactly the subtracted bouts); anything else that
    must go down (an overturn) is a discrepancy for a person.
    """
    if wins < 0 or losses < 0 or draws < 0:
        return False
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fighters
            SET wins = %s, losses = %s, draws = %s, updated_at = NOW()
            WHERE id = %s
              AND (%s + %s + %s) > (COALESCE(wins, 0) + COALESCE(losses, 0) + COALESCE(draws, 0))
              AND %s >= COALESCE(wins, 0)
              AND %s >= COALESCE(losses, 0)
              AND %s >= COALESCE(draws, 0)
            """,
            (wins, losses, draws, fighter_id, wins, losses, draws, wins, losses, draws),
        )
        return cursor.rowcount > 0


def set_fighter_record_corrected(
    connection: PgConnection,
    fighter_id: int,
    *,
    wins: int,
    losses: int,
    draws: int,
    removed: "tuple[int, int, int]",
) -> bool:
    """Write a record corrected by record_correcciones, even when it has FEWER
    bouts than the stored one (which bump_fighter_record, being monotonic, cannot).

    Used ONLY by refresh_fighter_records for a fighter with a verified correction
    (ESPN overall minus the bouts that must not count). `removed` is the
    (wins, losses, draws) the correction subtracted. Guarded at SQL level:
    - writes only when the record actually changes (IS DISTINCT FROM);
    - the stored record may drop ONLY by the subtracted bouts, component by
      component: stored_c <= new_c + removed_c for wins, losses and draws. So
      8-1-0 -> 8-0-0 (removed 0-1-0) passes, but 9-0-0 -> 8-0-0 (a stale ESPN
      read after a real win, or a concurrent run that wrote 9-0-0 after this one
      planned 8-0-0) and 8-0-0 -> 7-0-0 are rejected: a real bout is never
      erased through this door. A total-only bound would let both through.
    Returns True if a row was updated.
    """
    if wins < 0 or losses < 0 or draws < 0:
        return False
    if len(removed) != 3 or any(r < 0 for r in removed):
        return False
    removed_wins, removed_losses, removed_draws = removed
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fighters
            SET wins = %s, losses = %s, draws = %s, updated_at = NOW()
            WHERE id = %s
              AND (COALESCE(wins, 0), COALESCE(losses, 0), COALESCE(draws, 0))
                  IS DISTINCT FROM (%s, %s, %s)
              AND COALESCE(wins, 0) <= %s + %s
              AND COALESCE(losses, 0) <= %s + %s
              AND COALESCE(draws, 0) <= %s + %s
            """,
            (
                wins, losses, draws, fighter_id,
                wins, losses, draws,
                wins, removed_wins,
                losses, removed_losses,
                draws, removed_draws,
            ),
        )
        return cursor.rowcount > 0


def update_fighter_finish_stats(
    connection: PgConnection,
    fighter_id: int,
    *,
    wins_by_ko: int | None,
    wins_by_submission: int | None,
    first_round_finishes: int | None,
) -> bool:
    """Store the ufc.com career "athlete stats" — wins by KO, wins by submission
    and first-round finishes (migration 021).

    These are CAREER totals (same semantics as the stored W-L-D record), read
    from the ufc.com athlete hero block. NEW-VALUE-WINS: ufc.com is authoritative
    and the totals only grow, so the freshest scrape replaces whatever is stored
    (like update_fighter_standing_photo). Two guards: the caller passes a triple
    ONLY when a valid stats block parsed, so a None here (block absent / 404)
    never wipes a stored value (early return, no SQL); and an identical triple
    skips the row churn (IS DISTINCT FROM). Returns True if a row was updated.
    """
    if wins_by_ko is None or wins_by_submission is None or first_round_finishes is None:
        return False
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fighters
            SET wins_by_ko = %s,
                wins_by_submission = %s,
                first_round_finishes = %s,
                updated_at = NOW()
            WHERE id = %s
              AND (
                wins_by_ko IS DISTINCT FROM %s
                OR wins_by_submission IS DISTINCT FROM %s
                OR first_round_finishes IS DISTINCT FROM %s
              )
            """,
            (
                wins_by_ko,
                wins_by_submission,
                first_round_finishes,
                fighter_id,
                wins_by_ko,
                wins_by_submission,
                first_round_finishes,
            ),
        )
        return cursor.rowcount > 0

# Columns added by migration 032. Checked once per run so the daily cron keeps
# working (stats only) if the code ships before the migration is applied.
SOCIAL_LINK_COLUMNS = ("instagram_url", "x_url")


def fighter_social_columns_present(connection: PgConnection) -> bool:
    """True when fighters has BOTH instagram_url and x_url (migration 032)."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT count(*) FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'fighters'
              AND column_name IN %s
            """,
            (SOCIAL_LINK_COLUMNS,),
        )
        row = cursor.fetchone()
    return bool(row) and row[0] == len(SOCIAL_LINK_COLUMNS)


def update_fighter_social_links(
    connection: PgConnection,
    fighter_id: int,
    *,
    instagram_url: str | None,
    x_url: str | None,
) -> bool:
    """Store the Instagram / X profiles ufc.com lists for a fighter (migration 032).

    SETS, NEVER CLEARS: a None leaves that column as it is. Deleting a link
    ufc.com no longer lists (owner's decision, 18-oct-2026) is a separate,
    run-level step (clear_fighter_social_links) that enrich_athlete_stats only
    takes when the run as a whole looks sane: a ufc.com template change must
    not wipe every fighter's links in one sweep. Values arrive already
    normalized by ufc_social (the shape migration 032's CHECKs accept). An
    unchanged pair skips the row churn (IS DISTINCT FROM). Returns True if a
    row was updated.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE fighters
            SET instagram_url = COALESCE(%s, instagram_url),
                x_url = COALESCE(%s, x_url),
                updated_at = NOW()
            WHERE id = %s
              AND (
                instagram_url IS DISTINCT FROM COALESCE(%s, instagram_url)
                OR x_url IS DISTINCT FROM COALESCE(%s, x_url)
              )
            """,
            (instagram_url, x_url, fighter_id, instagram_url, x_url),
        )
        return cursor.rowcount > 0


def _social_column(column: str) -> str:
    # The column name is interpolated into SQL: only the two of migration 032.
    if column not in SOCIAL_LINK_COLUMNS:
        raise ValueError(f"not a social-link column: {column!r}")
    return column


def clear_fighter_social_links(
    connection: PgConnection, column: str, fighter_ids: list[int]
) -> int:
    """NULL ``column`` for these fighters (ufc.com no longer lists that network
    on their verified page). Only rows that still hold a link are touched.
    One statement for the whole run. Returns the number of links deleted."""
    if not fighter_ids:
        return 0
    column = _social_column(column)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            UPDATE fighters
            SET {column} = NULL,
                updated_at = NOW()
            WHERE id = ANY(%s)
              AND {column} IS NOT NULL
            """,
            (list(fighter_ids),),
        )
        return cursor.rowcount


def count_fighter_social_links_set(
    connection: PgConnection, column: str, fighter_ids: list[int]
) -> int:
    """How many of these fighters hold a link in ``column`` (read-only): what
    clear_fighter_social_links WOULD delete. Used by --dry-run."""
    if not fighter_ids:
        return 0
    column = _social_column(column)
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT count(*) FROM fighters WHERE id = ANY(%s) AND {column} IS NOT NULL",
            (list(fighter_ids),),
        )
        row = cursor.fetchone()
    return int(row[0]) if row else 0
