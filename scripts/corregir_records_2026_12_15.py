# -*- coding: utf-8 -*-
"""Fix three stale fighter records in production, 15-dic-2026 [C1].

Kept in the repo as the record of what was touched by hand and why. It is
idempotent: over an already fixed base it does nothing; over a base in any
other state it aborts without writing.

  * 9015 Farman Hasanov   6-0-0  -> 6-1-0   (ufc.com 6-1-0; ESPN lagged at 5-1-0
    and the nightly refresher skipped it as "not greater").
  * 6670 Andre Petroski  13-7-0  -> 14-7-0  (ufc.com 14-7-0).
  * 6632 Daniel Santos   14-3-0  -> 15-3-0  (ufc.com 15-3-0) AND
    espn_id 5362737 -> 4881997. 5362737 is another Daniel Santos ("Dansan",
    welterweight, 0-1-0), so ESPN could never move our record. 4881997 is
    "Willycat": featherweight, Chute Boxe, born 1995-03-12 (same birth_date as
    our row), ESPN record 15-3-0. Checked read-only on 15-dic: no other
    fighter holds 4881997 (fighters_espn_id_key is a partial UNIQUE index).

Usage (from the repo root):
    python scripts/corregir_records_2026_12_15.py                    # dry run, read-only
    python scripts/corregir_records_2026_12_15.py --apply --backup-dir <dir>

Without --apply it only reads, on a read-only session (DATABASE_URL). --apply
needs DATABASE_URL_OWNER (never falls back to the read-only key) and a
--backup-dir: the old values are dumped to JSON there BEFORE any UPDATE. The
three UPDATEs run in ONE transaction, each guarded by the old W-L-D (and the
old espn_id for Santos); if any guard misses, everything is rolled back.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@dataclass(frozen=True)
class Correction:
    fighter_id: int
    name: str
    old: tuple[int, int, int]
    new: tuple[int, int, int]
    old_espn_id: str | None = None
    new_espn_id: str | None = None


CORRECTIONS: tuple[Correction, ...] = (
    Correction(9015, "Farman Hasanov", (6, 0, 0), (6, 1, 0)),
    Correction(6670, "Andre Petroski", (13, 7, 0), (14, 7, 0)),
    Correction(
        6632, "Daniel Santos", (14, 3, 0), (15, 3, 0),
        old_espn_id="5362737", new_espn_id="4881997",
    ),
)

_IDS = [c.fighter_id for c in CORRECTIONS]

_SELECT_SQL = """
    SELECT id, name, wins, losses, draws, espn_id
    FROM fighters
    WHERE id = ANY(%(ids)s)
    ORDER BY id
"""

_ESPN_OWNER_SQL = """
    SELECT id, name
    FROM fighters
    WHERE espn_id = %(espn_id)s AND NOT (id = ANY(%(ids)s))
"""


# --------------------------------------------------------------------------- DB plumbing
def _env_file_value(key: str) -> str | None:
    path = os.path.join(RAIZ, ".env")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        for line in fh.read().splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"') or None
    return None


def _dsn(owner: bool) -> str:
    """Read-only URL (DATABASE_URL) to look, the owner's (DATABASE_URL_OWNER) to
    write. The environment wins over .env. Writing NEVER falls back to the
    read-only key."""
    key = "DATABASE_URL_OWNER" if owner else "DATABASE_URL"
    value = os.environ.get(key, "").strip() or _env_file_value(key)
    if not value:
        if owner:
            raise SystemExit(
                "--apply necesita DATABASE_URL_OWNER (en el entorno o en .env). No se ha escrito nada."
            )
        raise SystemExit("No hay DATABASE_URL (en el entorno o en .env).")
    return value


def _connect(dsn: str, readonly: bool):
    import psycopg2  # inside: importing this module must not require the DB

    if readonly:
        return psycopg2.connect(dsn, options="-c default_transaction_read_only=on")
    return psycopg2.connect(dsn)


# --------------------------------------------------------------------------- logic
def _read_rows(cur, for_update: bool = False) -> dict[int, dict]:
    sql = _SELECT_SQL + (" FOR UPDATE" if for_update else "")
    cur.execute(sql, {"ids": _IDS})
    rows = {}
    for r in cur.fetchall():
        rows[int(r[0])] = {
            "id": int(r[0]),
            "name": r[1],
            "wins": r[2],
            "losses": r[3],
            "draws": r[4],
            "espn_id": r[5],
        }
    return rows


def _wld(row: dict) -> tuple:
    return (row["wins"], row["losses"], row["draws"])


def _fmt(rec: tuple) -> str:
    return "-".join(str(x) for x in rec)


def _is_new(c: Correction, row: dict) -> bool:
    return _wld(row) == c.new and (c.new_espn_id is None or row["espn_id"] == c.new_espn_id)


def _is_old(c: Correction, row: dict) -> bool:
    return _wld(row) == c.old and (c.old_espn_id is None or row["espn_id"] == c.old_espn_id)


def check(cur, rows: dict[int, dict]) -> tuple[str, list[str]]:
    """Return ("old" | "new" | "mismatch", problems). "old" means every row is
    exactly in its expected old state and the fix can be applied."""
    problems: list[str] = []
    states: list[str] = []
    for c in CORRECTIONS:
        row = rows.get(c.fighter_id)
        if row is None:
            problems.append("id=%s (%s) no existe" % (c.fighter_id, c.name))
            continue
        if row["name"] != c.name:
            problems.append(
                "id=%s se llama %r, se esperaba %r" % (c.fighter_id, row["name"], c.name)
            )
            continue
        if _is_old(c, row):
            states.append("old")
        elif _is_new(c, row):
            states.append("new")
        else:
            esperado = _fmt(c.old) + (" espn_id=%s" % c.old_espn_id if c.old_espn_id else "")
            problems.append(
                "id=%s (%s) tiene %s espn_id=%s; se esperaba %s"
                % (c.fighter_id, c.name, _fmt(_wld(row)), row["espn_id"], esperado)
            )
    if problems:
        return "mismatch", problems
    if all(s == "new" for s in states):
        return "new", []
    if any(s == "new" for s in states):
        return "mismatch", ["corrección a medias: unos ya están corregidos y otros no"]

    for c in CORRECTIONS:
        if c.new_espn_id is None:
            continue
        cur.execute(_ESPN_OWNER_SQL, {"espn_id": c.new_espn_id, "ids": _IDS})
        for other_id, other_name in cur.fetchall():
            problems.append(
                "el espn_id %s ya lo tiene id=%s (%s)" % (c.new_espn_id, other_id, other_name)
            )
    if problems:
        return "mismatch", problems
    return "old", []


def _print_plan(rows: dict[int, dict]) -> None:
    for c in CORRECTIONS:
        row = rows[c.fighter_id]
        print("  id=%-5s %-16s %s  ->  %s" % (c.fighter_id, c.name, _fmt(_wld(row)), _fmt(c.new)))
        if c.new_espn_id:
            print("  %-22s espn_id %s  ->  %s" % ("", row["espn_id"], c.new_espn_id))


def _update_sql(c: Correction) -> str:
    set_espn = ", espn_id = %(new_espn_id)s" if c.new_espn_id else ""
    guard_espn = " AND espn_id = %(old_espn_id)s" if c.old_espn_id else ""
    return (
        "UPDATE fighters"
        " SET wins = %(new_wins)s, losses = %(new_losses)s, draws = %(new_draws)s"
        + set_espn
        + ", updated_at = NOW()"
        " WHERE id = %(id)s"
        " AND wins = %(old_wins)s AND losses = %(old_losses)s AND draws = %(old_draws)s"
        + guard_espn
        + " RETURNING id"
    )


def _update_params(c: Correction) -> dict:
    params = {
        "id": c.fighter_id,
        "new_wins": c.new[0], "new_losses": c.new[1], "new_draws": c.new[2],
        "old_wins": c.old[0], "old_losses": c.old[1], "old_draws": c.old[2],
    }
    if c.new_espn_id:
        params["new_espn_id"] = c.new_espn_id
    if c.old_espn_id:
        params["old_espn_id"] = c.old_espn_id
    return params


def _write_backup(backup_dir: str, rows: dict[int, dict]) -> str:
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = os.path.join(backup_dir, "backup_corregir_records_2026_12_15_%s.json" % stamp)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(
            {"taken_at": stamp, "rows": [rows[i] for i in sorted(rows)]},
            fh, ensure_ascii=False, indent=1,
        )
    return path


def _apply(conn, backup_dir: str) -> int:
    """One transaction: lock, re-check, back up, guarded UPDATEs, commit."""
    try:
        cur = conn.cursor()
        rows = _read_rows(cur, for_update=True)
        state, problems = check(cur, rows)
        if state != "old":
            conn.rollback()
            print("NO CUADRA al bloquear las filas. Nada escrito.")
            for p in problems:
                print("  -", p)
            return 1

        path = _write_backup(backup_dir, rows)
        print("copia de los valores viejos ->", path)

        for c in CORRECTIONS:
            cur.execute(_update_sql(c), _update_params(c))
            if cur.rowcount != 1:
                conn.rollback()
                print(
                    "NO CUADRA: el UPDATE de id=%s tocó %s filas. Deshecho todo, nada escrito."
                    % (c.fighter_id, cur.rowcount)
                )
                return 1

        after = _read_rows(cur)
        if not all(_is_new(c, after[c.fighter_id]) for c in CORRECTIONS):
            conn.rollback()
            print("NO CUADRA la comprobación final. Deshecho todo, nada escrito.")
            return 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    print()
    print("ESCRITO. Comprobación en caliente:")
    for c in CORRECTIONS:
        row = after[c.fighter_id]
        print("  id=%-5s %-16s %s  espn_id=%s" % (c.fighter_id, c.name, _fmt(_wld(row)), row["espn_id"]))
    return 0


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Corrige 3 récords desfasados (15-dic-2026).")
    parser.add_argument("--apply", action="store_true", help="escribe de verdad (DATABASE_URL_OWNER)")
    parser.add_argument("--backup-dir", help="carpeta donde dejar la copia JSON de los valores viejos")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    if args.apply:
        if not args.backup_dir:
            raise SystemExit("--apply necesita --backup-dir. No se ha escrito nada.")
        owner_dsn = _dsn(owner=True)  # fail before touching anything

    conn = _connect(_dsn(owner=False), readonly=True)
    try:
        cur = conn.cursor()
        rows = _read_rows(cur)
        state, problems = check(cur, rows)
    finally:
        conn.close()

    if state == "new":
        print("Nada que hacer: los tres récords ya están corregidos.")
        return 0
    if state == "mismatch":
        print("NO CUADRA. Nada escrito.")
        for p in problems:
            print("  -", p)
        return 1

    print("Antes  ->  después")
    _print_plan(rows)

    if not args.apply:
        print()
        print("ENSAYO. Nada escrito. Repite con --apply --backup-dir <carpeta> para ejecutarlo.")
        return 0

    print()
    wconn = _connect(owner_dsn, readonly=False)
    try:
        return _apply(wconn, args.backup_dir)
    finally:
        wconn.close()


if __name__ == "__main__":
    raise SystemExit(main())
