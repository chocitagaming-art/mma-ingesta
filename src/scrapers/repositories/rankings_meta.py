"""The ufc.com «Meta» ranking, in its own table (migration 040) [R1].

`rankings` keeps the media-panel ranking («All Rankings»), the one the rest of
the project reads. The Meta one («All Meta Rankings») never goes there: ten
places read `rankings` (champion, fighter page, the prediction model...).

The records are the same RankingRecord the media ranking uses; promotion_id is
ignored here (the table is UFC only).
"""

from __future__ import annotations

from datetime import date

import psycopg2.errors
from psycopg2.extensions import connection as PgConnection

from .rankings import RankingRecord

# Columns the scraper writes; tests/test_rankings_meta.py checks migration 040
# has every one of them.
META_COLUMNS = (
    "division",
    "rank_position",
    "fighter_id",
    "fighter_name",
    "is_champion",
    "rank_change",
    "snapshot_date",
    "ufc_updated_text",
)


class MetaTableMissing(RuntimeError):
    """rankings_meta does not exist yet: migration 040 is not applied."""


def delete_rankings_meta_for_snapshot(connection: PgConnection, snapshot_date: date) -> int:
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM rankings_meta WHERE snapshot_date = %s", (snapshot_date,)
            )
            return cursor.rowcount
    except psycopg2.errors.UndefinedTable as exc:
        raise MetaTableMissing(str(exc)) from exc


def insert_ranking_meta(
    connection: PgConnection, ranking: RankingRecord, ufc_updated_text: str | None
) -> None:
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO rankings_meta ({", ".join(META_COLUMNS)})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    ranking.division,
                    ranking.rank_position,
                    ranking.fighter_id,
                    ranking.fighter_name,
                    ranking.is_champion,
                    ranking.rank_change,
                    ranking.snapshot_date,
                    ufc_updated_text,
                ),
            )
    except psycopg2.errors.UndefinedTable as exc:
        raise MetaTableMissing(str(exc)) from exc


def latest_rankings_meta_snapshot(
    connection: PgConnection, on_or_before: date
) -> list[tuple] | None:
    """Rows of the last Meta snapshot on or before `on_or_before`, or None.

    Each row: (division, rank_position, is_champion, fighter_name, fighter_id,
    rank_change, ufc_updated_text), the shape rankings._snapshot_key compares.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT division, rank_position, is_champion, fighter_name, fighter_id,
                       rank_change, ufc_updated_text
                  FROM rankings_meta
                 WHERE snapshot_date = (
                         SELECT MAX(snapshot_date) FROM rankings_meta
                          WHERE snapshot_date <= %s
                       )
                """,
                (on_or_before,),
            )
            rows = cursor.fetchall()
    except psycopg2.errors.UndefinedTable as exc:
        raise MetaTableMissing(str(exc)) from exc
    return [tuple(row) for row in rows] or None
