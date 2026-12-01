# -*- coding: utf-8 -*-
"""Merge duplicate fighter records by FIXED id pairs, and fix contaminated
fields, with a backup in the same transaction (tasks u-i6a/b/c/d, 1-dec-2026).

WHY A NEW SCRIPT. The three old mergers (merge_duplicate_fighters,
reconcile, consolidate_fighters) group by name, so they miss Joe/Joseph,
Jose/Jose Miguel or Mark/Mark O.; they move red, blue and winner in three
separate UPDATEs, which breaks ``fights_winner_is_participant`` when the
duplicate won; and they forget that weigh_ins, fight_stats_rounds and
fight_bonuses are ON DELETE CASCADE (rows lost in silence) and that
hall_of_fame has no cascade (the DELETE fails). This one guesses nothing: the
pairs are a closed list below, each with the name and birth date both records
must have TODAY, verified against ufc.com.

HOMONYM GUARD. A pair whose two birth dates differ is two people, not a
duplicate, and is rejected before connecting. Records in ``NEVER_MERGE`` are
real homonyms (7007 Bruno «Blindado» Silva, the Montanha and Quinones
families) and can never be part of a merge.

WHAT --aplicar DOES, per batch, in ONE transaction (any failure rolls back
everything, backup included):
  0. Refuses to run on Friday or Saturday (Europe/Madrid) and while an event
     dated today or yesterday is not completed. ``SET LOCAL lock_timeout``.
  1. Checks: both records exist with the expected name and birth date; they
     never fought each other; every foreign key to fighters.id (read from
     pg_constraint, so a table added tomorrow is caught) is one this script
     knows how to move.
  2. Backup of every row of both records in the 10 tables into
     ``fusion_bak_<yyyymmdd>_<table>`` (plus ``bak_at`` and ``bak_lote``).
  3. fights: red, blue and winner in ONE UPDATE with CASE. fight_stats,
     fight_stats_rounds, weigh_ins, fight_bonuses and rankings: the
     duplicate's rows that would collide with a keeper row on a unique key are
     dropped (the keeper's row wins), the rest move. news and hall_of_fame
     move. ESPN history and espn_id move with ``transfer_espn_assets``.
  4. Keeper fields: NULLs filled from the duplicate (``FILL_COLUMNS``), then
     the fixed values of the pair (``impose``) win.
  5. 0 rows may still point to the duplicate (every FK column, dynamic) and
     only then the duplicate is deleted; table totals must have dropped by
     exactly the planned collisions, and the pair's expectations must hold.
A field fix (``FieldFix``, no merge) backs up its row and sets its fields;
with ``espn_id`` it also gives that id to a record that has none, after
checking no other record holds it, and clears espn_history_checked_at.

WHAT THE DRY RUN DOES (default): a READ ONLY session. Same checks, per-table
counts (duplicate / keeper / collisions), the keeper's fields before and
after, and every write statement validated with EXPLAIN (never executed; a
permission error on the read-only role still proves the SQL parses and plans
against the real schema). Nothing is written, not even the backup.

Usage (DATABASE_URL in the environment; --aplicar needs the owner role):
    python -m scripts.fusionar_fichas --lote u-i6b            # dry run
    python -m scripts.fusionar_fichas --lote u-i6b --aplicar  # writes
    python -m scripts.fusionar_fichas --lote u-i6c --json     # dry run as JSON
After --aplicar: POST /api/revalidate and the checks listed in the task.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from src.scrapers.repositories.espn_history import transfer_espn_assets

MADRID = ZoneInfo("Europe/Madrid")
BLOCKED_WEEKDAYS = {4: "viernes", 5: "sábado"}
LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '5s'"

# Real homonyms: never part of a merge (u-i6b, u-i6d).
NEVER_MERGE = frozenset({7007, 9110, 9115, 7260, 7289, 7570, 7855})

FIGHTER_COLUMNS = (
    "name", "nickname", "nationality", "birth_date", "wins", "losses", "draws",
    "height_cm", "reach_cm", "leg_reach_cm", "stance", "headshot_url",
    "full_body_url", "standing_body_url", "standing_body_url_l",
    "standing_body_url_r", "trains_at", "birth_place", "octagon_debut",
    "instagram_url", "x_url", "wins_by_ko", "wins_by_submission",
    "first_round_finishes", "fighter_facts", "fighter_qa", "espn_id", "source",
    "source_id",
)
# Identity keys are never imposed: birth_date is what the guard checks,
# espn_id travels with transfer_espn_assets and (source, source_id) is the
# upsert key of the importers.
ALLOWED_FIELDS = frozenset(FIGHTER_COLUMNS) - {"birth_date", "espn_id", "source", "source_id"}
FILL_COLUMNS = (
    "nickname", "stance", "height_cm", "reach_cm", "leg_reach_cm", "headshot_url",
    "full_body_url", "standing_body_url", "standing_body_url_l",
    "standing_body_url_r", "trains_at", "birth_place", "octagon_debut",
    "instagram_url", "x_url", "fighter_facts", "fighter_qa",
)

# Every FK column to fighters.id this script knows how to move (production,
# 1-dec-2026: 14 columns in 10 tables).
HANDLED_COLUMNS: dict[str, tuple[str, ...]] = {
    "fights": ("fighter_red_id", "fighter_blue_id", "winner_id"),
    "fight_stats": ("fighter_id",),
    "fight_stats_rounds": ("fighter_id",),
    "weigh_ins": ("fighter_id",),
    "fight_bonuses": ("fighter_id",),
    "rankings": ("fighter_id",),
    "news": ("fighter_id",),
    "hall_of_fame": ("fighter_id", "fighter_a_id", "fighter_b_id"),
    "fight_history_espn": ("fighter_id", "opponent_fighter_id"),
}
# Columns that, with fighter_id, make a unique key: a duplicate row matching a
# keeper row on them is dropped instead of moved. fight_bonuses uses
# (event, type) because of the partial index (event_id, bonus_type,
# fighter_id); fight_history_espn's collisions are dropped by
# transfer_espn_assets and only counted here.
DEDUP_KEYS: dict[str, tuple[str, ...]] = {
    "fight_stats": ("fight_id",),
    "fight_stats_rounds": ("fight_id", "round"),
    "weigh_ins": ("fight_id",),
    "fight_bonuses": ("event_id", "bonus_type"),
    "rankings": ("promotion_id", "division", "snapshot_date"),
    "fight_history_espn": ("espn_competition_id",),
}
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?$")


class Abort(Exception):
    """A check failed: the transaction must be rolled back."""


@dataclass(frozen=True)
class Identity:
    fighter_id: int
    names: tuple[str, ...]  # accepted current names (before / after the fix)
    birth_date: date


@dataclass(frozen=True)
class Merge:
    task: str
    duplicate: Identity
    keeper: Identity
    impose: dict[str, Any] = field(default_factory=dict)
    expect: dict[str, Any] = field(default_factory=dict)  # fights, espn_id


@dataclass(frozen=True)
class FieldFix:
    task: str
    fighter: Identity
    set_fields: dict[str, Any]
    # ESPN athlete id for a record that has none (checked by hand). Not in
    # set_fields because espn_id is an identity key: it gets its own checks
    # (no other record holds it, this one has no other) and clears
    # espn_history_checked_at so the history cron sweeps the career.
    espn_id: str | None = None


ESPN_HEADSHOT = "https://a.espncdn.com/i/headshots/mma/players/full/{}.png"

BATCHES: dict[str, list[Merge | FieldFix]] = {
    # Bruno «Bulldog» Silva (ufc.com /athlete/bruno-silva: Flyweight, 15-9-2,
    # Fight Ready, Piracicaba, 64 in, debut 7-sep-2019) is 1807 + 9152. The
    # 1807 carries Blindado's nickname, record, height and ESPN face; the 7007
    # (Blindado, Middleweight, 23-13-0) carries Bulldog's face, gym and facts.
    "u-i6b": [
        Merge(
            task="u-i6b",
            duplicate=Identity(9152, ("Bruno Silva",), date(1990, 3, 16)),
            keeper=Identity(1807, ("Bruno Silva",), date(1990, 3, 16)),
            impose={
                "nickname": "Bulldog",
                "wins": 15, "losses": 9, "draws": 2,
                "height_cm": Decimal("162.56"),
                "reach_cm": Decimal("165.1"),
                "headshot_url": ESPN_HEADSHOT.format("3895544"),
                "birth_place": "Piracicaba, SP, Brazil",
                "octagon_debut": date(2019, 9, 7),
            },
            expect={"fights": 13, "espn_id": "3895544"},
        ),
        FieldFix(
            task="u-i6b",
            fighter=Identity(7007, ("Bruno Silva",), date(1989, 7, 13)),
            set_fields={
                "nickname": "Blindado",
                "height_cm": Decimal("182.88"),
                "trains_at": "Evolucao Thai - Curitiba",
                "birth_place": "PB, Brazil",
                "octagon_debut": date(2021, 6, 19),
                "fighter_facts": None,
                "fighter_qa": None,
                # ESPN 4333158 checked on 1-dec-2026: «Bruno Silva "Blindado"»,
                # born 13/7/1989, Middleweight, Evolucao Thai.
                "headshot_url": ESPN_HEADSHOT.format("4333158"),
                # The 7007 carried Bulldog's SILVA_BRUNO_L_06-06 photo and his
                # 88.9 leg reach. Never NULL them: enrich_fullbody (daily)
                # refills any NULL of full_body_url / leg_reach_cm / trains_at
                # from the slug of the NAME, without skipping repeated names,
                # and /athlete/bruno-silva is Bulldog's page. Blindado's own
                # values, ufc.com /athlete/bruno-silva-blindado on 1-dec-2026:
                # hero photo of 30-mar-2024 (fight 4057), leg reach 42.00 in.
                "full_body_url": (
                    "https://www.ufc.com/images/styles/athlete_bio_full_body/s3/2024-10/4/"
                    "SILVA_BRUNO_L_3-30.png?itok=6v11Ste_"
                ),
                "leg_reach_cm": Decimal("106.7"),
            },
            # Same ESPN 4333158 as the headshot. Nobody holds it (as espn_id
            # or as espn source_id, 1-dec-2026). Without it link_upcoming,
            # which looks fighters up by espn_id, would create a new
            # espn/4333158 record the next time he is booked (the road that
            # created the 9152), and the ESPN history cron skips him.
            espn_id="4333158",
        ),
    ],
    # Keeper = the ufcstats record (its (source, source_id) is the importer's
    # upsert key); for Kropschot both are ESPN and the keeper is the one with
    # the fight.
    "u-i6c": [
        Merge(
            task="u-i6c",
            duplicate=Identity(7250, ("Jose Miguel Delgado",), date(1998, 4, 21)),
            keeper=Identity(6358, ("Jose Delgado", "Jose Miguel Delgado"), date(1998, 4, 21)),
            impose={
                "name": "Jose Miguel Delgado",
                "wins": 12, "losses": 3, "draws": 0,
                "birth_place": "Yuma, AZ, United States",
            },
            expect={"fights": 6, "espn_id": "5223435"},
        ),
        Merge(
            task="u-i6c",
            duplicate=Identity(9133, ("Joseph Kropschot",), date(1995, 6, 19)),
            keeper=Identity(9150, ("Joe Kropschot",), date(1995, 6, 19)),
            expect={"fights": 1, "espn_id": "4687604"},
        ),
        Merge(
            task="u-i6c",
            duplicate=Identity(3653, ("Mark O. Madsen",), date(1984, 9, 23)),
            keeper=Identity(7279, ("Mark Madsen",), date(1984, 9, 23)),
            impose={"nickname": "The Olympian"},
            expect={"fights": 6, "espn_id": "4409220"},
        ),
        Merge(
            task="u-i6c",
            duplicate=Identity(7247, ("Robert Ruchała",), date(1998, 5, 15)),
            keeper=Identity(9065, ("Robert Ruchala",), date(1998, 5, 15)),
            impose={"nickname": "Faker"},
            expect={"fights": 2, "espn_id": "5100571"},
        ),
    ],
    # Not duplicates: two other people carrying someone else's data.
    "u-i6d": [
        # 9110 is ESPN 4389073 «Henrique da Silva Lopes» (born 8/3/1985,
        # 6'3", BH Rhinos, no ESPN headshot); the UFC's José Montanha is 9115.
        FieldFix(
            task="u-i6d",
            fighter=Identity(9110, ("Jose Montanha da Silva", "Henrique da Silva Lopes"), date(1985, 3, 8)),
            set_fields={
                "name": "Henrique da Silva Lopes",
                "height_cm": Decimal("190.5"),
                "reach_cm": None,
                "leg_reach_cm": None,
                "headshot_url": None,
                "full_body_url": None,
                "standing_body_url": None,
                "standing_body_url_l": None,
                "standing_body_url_r": None,
                "instagram_url": None,
                "x_url": None,
                "trains_at": None,
                "birth_place": None,
                "octagon_debut": None,
                "wins_by_ko": None,
                "wins_by_submission": None,
                "first_round_finishes": None,
                "fighter_facts": None,
                "fighter_qa": None,
            },
        ),
        # x.com/TecoDCzac is 7570 Jose «Teco» Quinonez's account.
        FieldFix(
            task="u-i6d",
            fighter=Identity(7855, ("Michel Quinones",), date(1984, 12, 22)),
            set_fields={"x_url": None},
        ),
    ],
}


# --------------------------------------------------------------------------
# pure helpers
# --------------------------------------------------------------------------


def blocked_day(now: datetime) -> str | None:
    """Spanish name of the day if ``now`` falls on Friday or Saturday in
    Madrid (fight week: nothing touches the database), else None."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return BLOCKED_WEEKDAYS.get(now.astimezone(MADRID).weekday())


def validate_operations(ops: list[Merge | FieldFix]) -> list[str]:
    """Static problems of the list (Spanish, for the operator)."""
    errors: list[str] = []
    for op in ops:
        if isinstance(op, Merge):
            dup, keep = op.duplicate, op.keeper
            label = f"{dup.fighter_id} → {keep.fighter_id}"
            if dup.fighter_id == keep.fighter_id:
                errors.append(f"{label}: el duplicado y el keeper son la misma ficha")
            if dup.birth_date != keep.birth_date:
                errors.append(
                    f"{label}: nacimiento distinto ({dup.birth_date} / {keep.birth_date}): "
                    "son homónimos, no se fusionan"
                )
            vetoed = {dup.fighter_id, keep.fighter_id} & NEVER_MERGE
            if vetoed:
                errors.append(f"{label}: {sorted(vetoed)} es un homónimo real y nunca se fusiona")
            fields = op.impose
        else:
            label = str(op.fighter.fighter_id)
            fields = op.set_fields
            if op.espn_id is not None and not re.fullmatch(r"[0-9]+", op.espn_id):
                errors.append(f"{label}: espn_id {op.espn_id!r} no es un id de ESPN")
        bad = set(fields) - ALLOWED_FIELDS
        if bad:
            errors.append(f"{label}: campos no permitidos {sorted(bad)}")
    merges = [op for op in ops if isinstance(op, Merge)]
    dups = [m.duplicate.fighter_id for m in merges]
    if len(dups) != len(set(dups)):
        errors.append("un duplicado aparece en dos pares")
    if set(dups) & {m.keeper.fighter_id for m in merges}:
        errors.append("una ficha es duplicado en un par y keeper en otro")
    return errors


def _ident(name: str) -> str:
    if not _IDENT.match(name):
        raise Abort(f"nombre de tabla o columna inesperado: {name!r}")
    return name


def _conflict_where(table: str) -> str:
    keys = " AND ".join(f"k.{c} IS NOT DISTINCT FROM t.{c}" for c in DEDUP_KEYS[table])
    return (
        f"t.fighter_id = %(dup)s AND EXISTS (SELECT 1 FROM {table} k "
        f"WHERE k.fighter_id = %(keep)s AND {keys})"
    )


def _case(column: str) -> str:
    return f"{column} = CASE WHEN {column} = %(dup)s THEN %(keep)s ELSE {column} END"


def merge_statements(merge: Merge) -> list[tuple[str, dict]]:
    """Every write of a merge except transfer_espn_assets, in order."""
    args = {"dup": merge.duplicate.fighter_id, "keep": merge.keeper.fighter_id}
    out: list[tuple[str, dict]] = []
    fights = HANDLED_COLUMNS["fights"]
    out.append((
        "-- fusion:move_fights\nUPDATE fights SET "
        + ", ".join(_case(c) for c in fights)
        + ", updated_at = now() WHERE %(dup)s IN (" + ", ".join(fights) + ")",
        args,
    ))
    for table in ("fight_stats", "fight_stats_rounds", "weigh_ins", "fight_bonuses", "rankings"):
        out.append((f"-- fusion:dedupe\nDELETE FROM {table} t WHERE {_conflict_where(table)}", args))
        out.append((f"-- fusion:move\nUPDATE {table} SET fighter_id = %(keep)s WHERE fighter_id = %(dup)s", args))
    out.append(("-- fusion:move\nUPDATE news SET fighter_id = %(keep)s WHERE fighter_id = %(dup)s", args))
    hof = HANDLED_COLUMNS["hall_of_fame"]
    out.append((
        "-- fusion:move\nUPDATE hall_of_fame SET " + ", ".join(_case(c) for c in hof)
        + " WHERE %(dup)s IN (" + ", ".join(hof) + ")",
        args,
    ))
    return out


def field_statements(merge: Merge) -> list[tuple[str, dict]]:
    """Fill the keeper's NULLs from the duplicate, then impose the pair's values."""
    args = {"dup": merge.duplicate.fighter_id, "keep": merge.keeper.fighter_id}
    fill = ", ".join(f"{c} = COALESCE(k.{c}, d.{c})" for c in FILL_COLUMNS)
    out = [(
        f"-- fusion:fill\nUPDATE fighters k SET {fill}, updated_at = now() "
        "FROM fighters d WHERE k.id = %(keep)s AND d.id = %(dup)s",
        args,
    )]
    if merge.impose:
        out.append(_set_statement(merge.keeper.fighter_id, merge.impose))
    return out


def _set_statement(fighter_id: int, values: dict[str, Any]) -> tuple[str, dict]:
    params: dict[str, Any] = {"id": fighter_id}
    sets = []
    for i, (column, value) in enumerate(values.items()):
        if column not in ALLOWED_FIELDS:
            raise Abort(f"campo no permitido: {column}")
        params[f"v{i}"] = value
        sets.append(f"{column} = %(v{i})s")
    return (
        "-- fusion:impose\nUPDATE fighters SET " + ", ".join(sets)
        + ", updated_at = now() WHERE id = %(id)s",
        params,
    )


def _espn_id_statement(fighter_id: int, espn_id: str) -> tuple[str, dict]:
    return (
        "-- fusion:set_espn_id\nUPDATE fighters SET espn_id = %(espn)s, "
        "espn_history_checked_at = NULL, updated_at = now() "
        "WHERE id = %(id)s AND espn_id IS NULL RETURNING id",
        {"id": fighter_id, "espn": espn_id},
    )


def _backup_statements(
    ids: list[int], lote: str, bak_day: str, tables: dict[str, tuple[str, ...]]
) -> list[tuple[str, str, dict, str]]:
    """(create, insert, params, select) per table; ``select`` is what the dry
    run EXPLAINs (the backup table does not exist yet)."""
    out = []
    for table, columns in {"fighters": ("id",), **tables}.items():
        bak = _ident(f"fusion_bak_{bak_day}_{table}")
        where = " OR ".join(f"t.{c} = ANY(%(ids)s)" for c in columns)
        select = f"SELECT now(), %(lote)s::text, t.* FROM {table} t WHERE {where}"
        create = (
            f"-- fusion:backup\nCREATE TABLE IF NOT EXISTS {bak} AS "
            f"SELECT now() AS bak_at, ''::text AS bak_lote, t.* FROM {table} t WITH NO DATA"
        )
        insert = f"-- fusion:backup\nINSERT INTO {bak} {select}"
        out.append((create, insert, {"ids": ids, "lote": lote}, select))
    return out


# --------------------------------------------------------------------------
# database reads
# --------------------------------------------------------------------------


def _scalar(cur, sql: str, params=None) -> Any:
    cur.execute(sql, params)
    row = cur.fetchone()
    return row[0] if row else None


def _identities(cur, identities: list[Identity]) -> list[str]:
    """Problems with the records' current identity (empty list = OK)."""
    ids = [i.fighter_id for i in identities]
    cur.execute("-- fusion:identity\nSELECT id, name, birth_date FROM fighters WHERE id = ANY(%s)", (ids,))
    found = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
    problems = []
    for ident in identities:
        if ident.fighter_id not in found:
            problems.append(f"la ficha {ident.fighter_id} no existe (¿ya fusionada?)")
            continue
        name, born = found[ident.fighter_id]
        if name not in ident.names:
            problems.append(f"{ident.fighter_id} se llama {name!r}, se esperaba {' o '.join(map(repr, ident.names))}")
        if born != ident.birth_date:
            problems.append(f"{ident.fighter_id} nació el {born}, se esperaba {ident.birth_date}")
    return problems


def _shared_fights(cur, dup: int, keep: int) -> list[int]:
    cur.execute(
        "-- fusion:shared_fights\nSELECT id FROM fights WHERE "
        "(fighter_red_id = %(dup)s AND fighter_blue_id = %(keep)s) OR "
        "(fighter_red_id = %(keep)s AND fighter_blue_id = %(dup)s) ORDER BY id",
        {"dup": dup, "keep": keep},
    )
    return [row[0] for row in cur.fetchall()]


def _espn_id_problems(cur, fighter_id: int, espn_id: str, current: str | None) -> list[str]:
    """Why ``espn_id`` cannot be given to ``fighter_id`` (empty list = OK)."""
    problems = []
    if current is not None:
        problems.append(f"{fighter_id} ya tiene el espn_id {current}; no se le pone {espn_id}")
    cur.execute(
        "-- fusion:espn_owner\nSELECT id FROM fighters WHERE id <> %(id)s AND "
        "(espn_id = %(espn)s OR (source = 'espn' AND source_id = %(espn)s)) ORDER BY id",
        {"id": fighter_id, "espn": espn_id},
    )
    owners = [row[0] for row in cur.fetchall()]
    if owners:
        problems.append(f"el espn_id {espn_id} ya es de {owners}")
    return problems


def _live_events(cur) -> list[tuple]:
    cur.execute(
        "-- fusion:live_events\nSELECT id, name, event_date FROM events "
        "WHERE event_date BETWEEN current_date - 1 AND current_date "
        "AND status IS DISTINCT FROM 'completed' ORDER BY event_date"
    )
    return list(cur.fetchall())


def fk_columns(cur) -> list[tuple[str, str]]:
    """Every (table, column) with a foreign key to fighters.id, from the catalog."""
    cur.execute(
        "-- fusion:fk_columns\n"
        "SELECT c.conrelid::regclass::text, a.attname FROM pg_constraint c "
        "CROSS JOIN LATERAL unnest(c.conkey) AS k(attnum) "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum "
        "WHERE c.contype = 'f' AND c.confrelid = 'fighters'::regclass ORDER BY 1, 2"
    )
    return [(str(t), str(c)) for t, c in cur.fetchall()]


def _unknown_fk(columns: list[tuple[str, str]]) -> list[str]:
    handled = {(t, c) for t, cols in HANDLED_COLUMNS.items() for c in cols}
    return [f"{t}.{c}" for t, c in columns if (t.split(".")[-1], c) not in handled]


def _ref_counts(cur, fighter_id: int) -> dict[str, int]:
    out = {}
    for table, columns in HANDLED_COLUMNS.items():
        for column in columns:
            out[f"{table}.{column}"] = int(_scalar(
                cur, f"-- fusion:count\nSELECT count(*) FROM {table} WHERE {column} = %s", (fighter_id,)
            ) or 0)
    return out


def _conflicts(cur, dup: int, keep: int) -> dict[str, int]:
    return {
        table: int(_scalar(
            cur, f"-- fusion:conflicts\nSELECT count(*) FROM {table} t WHERE {_conflict_where(table)}",
            {"dup": dup, "keep": keep},
        ) or 0)
        for table in DEDUP_KEYS
    }


def _totals(cur) -> dict[str, int]:
    return {
        table: int(_scalar(cur, f"-- fusion:total\nSELECT count(*) FROM {table}") or 0)
        for table in ("fighters", *HANDLED_COLUMNS)
    }


def _fighter_row(cur, fighter_id: int) -> dict[str, Any] | None:
    cur.execute(
        f"-- fusion:fighter_row\nSELECT {', '.join(FIGHTER_COLUMNS)} FROM fighters WHERE id = %s",
        (fighter_id,),
    )
    row = cur.fetchone()
    return dict(zip(FIGHTER_COLUMNS, row)) if row else None


def _fights_of(cur, fighter_id: int) -> int:
    return int(_scalar(
        cur, "-- fusion:fights_of\nSELECT count(*) FROM fights WHERE %s IN (fighter_red_id, fighter_blue_id)",
        (fighter_id,),
    ) or 0)


def _explain(cur, sql: str, params) -> str | None:
    """None if Postgres parses and plans ``sql`` (never executes it)."""
    import psycopg2

    cur.execute("SAVEPOINT fusion_explain")
    try:
        cur.execute("EXPLAIN " + sql, params)
    except psycopg2.Error as exc:
        cur.execute("ROLLBACK TO SAVEPOINT fusion_explain")
        # 42501: the read-only role may not write; 25006: read-only
        # transaction. Both are raised after parse analysis and planning.
        if exc.pgcode in ("42501", "25006"):
            return None
        return f"{exc.pgcode}: {(exc.pgerror or str(exc)).strip()}"
    cur.execute("RELEASE SAVEPOINT fusion_explain")
    return None


# --------------------------------------------------------------------------
# dry run and apply
# --------------------------------------------------------------------------


def _predicted_fields(keeper: dict | None, dup: dict | None, impose: dict) -> dict:
    if keeper is None:
        return {}
    after = dict(keeper)
    if dup is not None:
        for column in FILL_COLUMNS:
            if after.get(column) is None:
                after[column] = dup.get(column)
        if after.get("espn_id") is None:
            after["espn_id"] = dup.get("espn_id")
    after.update(impose)
    return after


def _diff(before: dict | None, after: dict) -> dict[str, list]:
    if before is None:
        return {}
    return {c: [before.get(c), after.get(c)] for c in after if before.get(c) != after.get(c)}


def plan_operation(cur, op: Merge | FieldFix) -> dict:
    """Read-only: what ``apply_operation`` would do, and every reason it would
    abort, under ``problemas``. Executes only SELECT and EXPLAIN."""
    if isinstance(op, FieldFix):
        ident = op.fighter
        problems = _identities(cur, [ident])
        before = _fighter_row(cur, ident.fighter_id)
        after = dict(before or {})
        after.update(op.set_fields)
        statements = [_set_statement(ident.fighter_id, op.set_fields)]
        if op.espn_id is not None:
            problems += _espn_id_problems(cur, ident.fighter_id, op.espn_id, (before or {}).get("espn_id"))
            after["espn_id"] = op.espn_id
            statements.append(_espn_id_statement(ident.fighter_id, op.espn_id))
        bad_sql = [e for e in (_explain(cur, s, p) for s, p in statements) if e]
        problems += [f"SQL inválida: {e}" for e in bad_sql]
        return {
            "tarea": op.task, "tipo": "correccion", "ficha": ident.fighter_id,
            "nombre": (before or {}).get("name"), "cambios": _diff(before, after),
            "sql_validadas": len(statements) - len(bad_sql), "sql_total": len(statements),
            "problemas": problems,
        }

    dup, keep = op.duplicate.fighter_id, op.keeper.fighter_id
    problems = _identities(cur, [op.duplicate, op.keeper])
    shared = _shared_fights(cur, dup, keep)
    if shared:
        problems.append(f"comparten las peleas {shared}")
    unknown = _unknown_fk(fk_columns(cur))
    if unknown:
        problems.append(f"claves foráneas sin tratar: {unknown}")

    dup_refs, keep_refs = _ref_counts(cur, dup), _ref_counts(cur, keep)
    conflicts = _conflicts(cur, dup, keep)
    tables: dict[str, dict] = {}
    for key in dup_refs:
        table, column = key.split(".")
        dropped = conflicts.get(table, 0) if column == "fighter_id" else 0
        tables[key] = {
            "dup": dup_refs[key], "keeper": keep_refs[key], "choques": dropped,
            "keeper_despues": keep_refs[key] + dup_refs[key] - dropped,
        }
    # Per-table summary: rows touching the duplicate in any column (a fight
    # the duplicate fought and won counts once).
    for table, columns in HANDLED_COLUMNS.items():
        where = " OR ".join(f"{c} = %(id)s" for c in columns)
        tables[table] = {"dup": int(_scalar(
            cur, f"-- fusion:count\nSELECT count(*) FROM {table} WHERE {where}", {"id": dup}
        ) or 0)}

    dup_row, keep_row = _fighter_row(cur, dup), _fighter_row(cur, keep)
    after = _predicted_fields(keep_row, dup_row, op.impose)
    predicted = {
        "fights": _fights_of(cur, keep) + _fights_of(cur, dup) - len(shared),
        "espn_id": after.get("espn_id"),
    }
    lost_espn = None
    if dup_row and keep_row and dup_row.get("espn_id") and keep_row.get("espn_id"):
        lost_espn = dup_row["espn_id"]
    expectations = {
        k: {"esperado": v, "previsto": predicted.get(k), "ok": predicted.get(k) == v}
        for k, v in op.expect.items()
    }
    problems += [
        f"esperado {k}={e['esperado']}, saldría {e['previsto']}"
        for k, e in expectations.items() if not e["ok"]
    ]

    statements = [(s, p) for s, p in merge_statements(op)] + field_statements(op)
    statements += [(sel, prm) for _, _, prm, sel in _backup_statements([dup, keep], op.task, "00000000", HANDLED_COLUMNS)]
    statements.append(("-- fusion:delete_fighter\nDELETE FROM fighters WHERE id = %(dup)s RETURNING id", {"dup": dup}))
    bad_sql = [e for e in (_explain(cur, s, p) for s, p in statements) if e]
    problems += [f"SQL inválida: {e}" for e in bad_sql]

    return {
        "tarea": op.task, "tipo": "fusion", "duplicado": dup, "keeper": keep,
        "nombre": (keep_row or {}).get("name"), "peleas_compartidas": shared,
        "tablas": tables, "choques": conflicts, "espn_id_perdido": lost_espn,
        "cambios_keeper": _diff(keep_row, after), "esperado": expectations,
        "sql_validadas": len(statements) - len(bad_sql), "sql_total": len(statements),
        "problemas": problems,
    }


def apply_operation(cur, op: Merge | FieldFix, *, lote: str, bak_day: str) -> dict:
    """Write one operation inside the caller's transaction. Raises Abort
    (the caller rolls back) at the first failed check."""
    cur.execute(LOCK_TIMEOUT_SQL)
    if isinstance(op, FieldFix):
        ident = op.fighter
        problems = _identities(cur, [ident])
        if problems:
            raise Abort("; ".join(problems))
        before = _fighter_row(cur, ident.fighter_id)
        if op.espn_id is not None:
            problems = _espn_id_problems(cur, ident.fighter_id, op.espn_id, (before or {}).get("espn_id"))
            if problems:
                raise Abort("; ".join(problems))
        for create, insert, params, _ in _backup_statements([ident.fighter_id], lote, bak_day, {}):
            cur.execute(create)
            cur.execute(insert, params)
        cur.execute(*_set_statement(ident.fighter_id, op.set_fields))
        if op.espn_id is not None:
            cur.execute(*_espn_id_statement(ident.fighter_id, op.espn_id))
            if cur.rowcount != 1:
                raise Abort(f"el espn_id {op.espn_id} no se pudo poner a {ident.fighter_id}")
        after = _fighter_row(cur, ident.fighter_id)
        return {"tarea": op.task, "tipo": "correccion", "ficha": ident.fighter_id,
                "cambios": _diff(before, after or {})}

    dup, keep = op.duplicate.fighter_id, op.keeper.fighter_id
    problems = _identities(cur, [op.duplicate, op.keeper])
    if problems:
        raise Abort("; ".join(problems))
    shared = _shared_fights(cur, dup, keep)
    if shared:
        raise Abort(f"{dup} y {keep} comparten las peleas {shared}")
    columns = fk_columns(cur)
    unknown = _unknown_fk(columns)
    if unknown:
        raise Abort(f"claves foráneas hacia fighters sin tratar: {unknown}")

    conflicts = _conflicts(cur, dup, keep)
    totals_before = _totals(cur)
    refs_before = {"dup": _ref_counts(cur, dup), "keeper": _ref_counts(cur, keep)}
    keep_before = _fighter_row(cur, keep)

    for create, insert, params, _ in _backup_statements([dup, keep], lote, bak_day, HANDLED_COLUMNS):
        cur.execute(create)
        cur.execute(insert, params)

    for sql, params in merge_statements(op):
        cur.execute(sql, params)
    transfer_espn_assets(cur, dup, keep)
    for sql, params in field_statements(op):
        cur.execute(sql, params)

    leftovers = []
    for table, column in columns:
        n = int(_scalar(
            cur, f"-- fusion:leftover\nSELECT count(*) FROM {_ident(table)} WHERE {_ident(column)} = %s", (dup,)
        ) or 0)
        if n:
            leftovers.append(f"{table}.{column}={n}")
    if leftovers:
        raise Abort(f"aún apuntan a {dup}: {leftovers}")

    cur.execute("-- fusion:delete_fighter\nDELETE FROM fighters WHERE id = %(dup)s RETURNING id", {"dup": dup})
    if cur.rowcount != 1:
        raise Abort(f"el DELETE de {dup} borró {cur.rowcount} filas")

    totals_after = _totals(cur)
    expected_delta = {t: -conflicts.get(t, 0) for t in totals_before}
    expected_delta["fighters"] = -1
    wrong = {
        t: totals_after[t] - totals_before[t]
        for t in totals_before
        if totals_after[t] - totals_before[t] != expected_delta[t]
    }
    if wrong:
        raise Abort(f"filas perdidas o de más: {wrong} (se esperaba {expected_delta})")

    keep_after = _fighter_row(cur, keep) or {}
    actual = {"fights": _fights_of(cur, keep), "espn_id": keep_after.get("espn_id")}
    failed = {k: (v, actual.get(k)) for k, v in op.expect.items() if actual.get(k) != v}
    if failed:
        raise Abort(f"comprobación posterior fallida (esperado, real): {failed}")

    return {
        "tarea": op.task, "tipo": "fusion", "duplicado": dup, "keeper": keep,
        "antes": {"referencias": refs_before, "totales": totals_before},
        "despues": {"referencias_keeper": _ref_counts(cur, keep), "totales": totals_after},
        "choques_quitados": conflicts, "cambios_keeper": _diff(keep_before, keep_after),
    }


# --------------------------------------------------------------------------
# output and entry point
# --------------------------------------------------------------------------


def _show(value: Any) -> str:
    if isinstance(value, (list, dict)):
        return f"<{len(value)} elem.>"
    if isinstance(value, str) and len(value) > 60:
        return repr(value[:57] + "...")
    return repr(value) if isinstance(value, str) else str(value)


def _print_plan(plan: dict) -> None:
    status = "OK" if not plan["problemas"] else "FALLARÍA"
    if plan["tipo"] == "correccion":
        print(f"== {plan['tarea']} · corrección de {plan['ficha']} ({plan['nombre']}) → {status}")
    else:
        print(f"== {plan['tarea']} · fusión {plan['duplicado']} → {plan['keeper']} ({plan['nombre']}) → {status}")
        print(f"   {'columna':<34}{'dup':>6}{'keeper':>8}{'choques':>9}{'keeper después':>16}")
        for key, row in plan["tablas"].items():
            if "." not in key or not (row["dup"] or row["keeper"]):
                continue
            print(f"   {key:<34}{row['dup']:>6}{row['keeper']:>8}{row['choques']:>9}{row['keeper_despues']:>16}")
        if plan["espn_id_perdido"]:
            print(f"   espn_id {plan['espn_id_perdido']} del duplicado se pierde (el keeper ya tiene uno)")
        for k, e in plan["esperado"].items():
            print(f"   esperado {k}: {e['esperado']} · previsto: {e['previsto']} {'✓' if e['ok'] else '✗'}")
    cambios = plan.get("cambios") or plan.get("cambios_keeper") or {}
    for column, (before, after) in cambios.items():
        print(f"   {column}: {_show(before)} → {_show(after)}")
    print(f"   SQL de escritura validada con EXPLAIN: {plan['sql_validadas']}/{plan['sql_total']}")
    for p in plan["problemas"]:
        print(f"   ✗ {p}")
    print()


def _json_default(o: Any) -> Any:
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if isinstance(o, Decimal):
        return float(o)
    return str(o)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fusiona fichas por pares fijos de ids (u-i6).")
    parser.add_argument("--lote", required=True, choices=sorted(BATCHES))
    parser.add_argument("--aplicar", action="store_true", help="escribe (por defecto: ensayo en seco)")
    parser.add_argument("--dry-run", action="store_true", help="ensayo en seco (es lo que hace por defecto)")
    parser.add_argument("--json", action="store_true", help="salida en JSON")
    args = parser.parse_args(argv)
    if args.aplicar and args.dry_run:
        parser.error("--aplicar y --dry-run son incompatibles")
    return args


def _connect(readonly: bool):
    """Without --aplicar the SESSION is read-only, so Postgres itself refuses
    any write. With --aplicar set_session is not called, so a
    PGOPTIONS='-c default_transaction_read_only=on' still wins."""
    import psycopg2

    from src.scrapers.config import get_settings

    connection = psycopg2.connect(get_settings().database_url)
    if readonly:
        connection.set_session(readonly=True)
    return connection


def main(argv: list[str] | None = None, *, now: datetime | None = None, connect=None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    now = now or datetime.now(timezone.utc)
    ops = BATCHES[args.lote]
    errors = validate_operations(ops)
    if errors:
        for e in errors:
            print(f"ABORTA: {e}")
        return 1
    if args.aplicar:
        day = blocked_day(now)
        if day:
            print(f"ABORTA: hoy es {day} en Madrid. Ni viernes ni sábado se toca la base.")
            return 1

    connection = (connect or _connect)(readonly=not args.aplicar)
    try:
        with connection.cursor() as cur:
            cur.execute(LOCK_TIMEOUT_SQL)
            live = _live_events(cur)
            if not args.aplicar:
                plans = [plan_operation(cur, op) for op in ops]
                connection.rollback()
                if args.json:
                    print(json.dumps({"lote": args.lote, "eventos_en_curso": live, "operaciones": plans},
                                     default=_json_default, ensure_ascii=False, indent=1))
                else:
                    print(f"ENSAYO EN SECO del lote {args.lote} (sesión de solo lectura; nada escrito)\n")
                    if live:
                        print(f"   ⚠ hoy --aplicar abortaría: evento sin terminar {live}\n")
                    for plan in plans:
                        _print_plan(plan)
                    if blocked_day(now):
                        print(f"⚠ hoy es {blocked_day(now)} en Madrid: --aplicar abortaría.")
                return 0 if all(not p["problemas"] for p in plans) else 1

            if live:
                raise Abort(f"hay un evento de hoy o de ayer sin terminar: {live}")
            bak_day = now.astimezone(MADRID).strftime("%Y%m%d")
            results = [apply_operation(cur, op, lote=args.lote, bak_day=bak_day) for op in ops]
        connection.commit()
        print(json.dumps({"lote": args.lote, "aplicado": True, "copia": f"fusion_bak_{bak_day}_*",
                          "operaciones": results}, default=_json_default, ensure_ascii=False, indent=1))
        return 0
    except Abort as exc:
        connection.rollback()
        print(f"ABORTA (nada escrito, transacción deshecha): {exc}")
        return 1
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


if __name__ == "__main__":
    sys.exit(main())
