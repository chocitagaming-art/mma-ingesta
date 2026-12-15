# -*- coding: utf-8 -*-
"""Fix three stale fighter records in production, and Daniel Santos's ESPN
history, 15-dic-2026 [C1] [C1b].

Kept in the repo as the record of what was touched by hand and why. It is
idempotent: over an already fixed base it does nothing; over a base in any
unexpected state it aborts without writing.

  * 9015 Farman Hasanov   6-0-0  -> 6-1-0   (ufc.com 6-1-0; ESPN lagged at 5-1-0
    and the nightly refresher skipped it as "not greater").
  * 6670 Andre Petroski  13-7-0  -> 14-7-0  (ufc.com 14-7-0).
  * 6632 Daniel Santos   14-3-0  -> 15-3-0  (ufc.com 15-3-0) AND
    espn_id 5362737 -> 4881997, with espn_history_checked_at -> NULL so the
    Tuesday cron re-sweeps his career under the right id. 5362737 is another
    Daniel Santos ("Dansan", welterweight, 0-1-0), so ESPN could never move our
    record. 4881997 is "Willycat": featherweight, Chute Boxe, born 1995-03-12
    (same birth_date as our row), ESPN record 15-3-0. Checked read-only on
    15-dic: no other fighter holds 4881997 (fighters_espn_id_key is a partial
    UNIQUE index).
  * [C1b] Dansan's career leaked into ours through the wrong espn_id:
      - fight_history_espn 8810: Dansan's loss to Jefferson Nascimento
        (opponent_espn_id 5362725, MAC 1, 19-ene-2020) filed under our 6632.
        DELETED, only if fighter_id=6632 and opponent_espn_id='5362725'.
      - fight_history_espn 14391: Nascimento's (9029) win over Dansan
        (opponent_espn_id 5362737) linked to our 6632. opponent_fighter_id ->
        NULL, only if opponent_espn_id='5362737' and opponent_fighter_id=6632.
    Both rows checked read-only on 15-dic; nothing references
    fight_history_espn (no FK, no trigger).

ORDER WITH C2. The nightly refresher (C2) may move a W-L-D to its new value
before this runs (it reads ufc.com). A record already at its new value counts
as done; Santos's espn_id and the history cleanup still go ahead. Each part is
"pending" (old state), "done" (new state) or a mismatch (anything else); one
mismatch aborts everything.

Usage (from the repo root):
    python scripts/corregir_records_2026_12_15.py                    # dry run, read-only
    python scripts/corregir_records_2026_12_15.py --apply --backup-dir <dir>

Without --apply it only reads, on a read-only session (DATABASE_URL). --apply
needs DATABASE_URL_OWNER (never falls back to the read-only key) and a
--backup-dir: every row it may touch (the three fighters, history rows 8810 and
14391 in full) is dumped to JSON there BEFORE any write. All writes run in ONE
transaction, each guarded by the old values; if any guard misses, everything is
rolled back.
"""
from __future__ import annotations

import argparse
import datetime as _dt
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


@dataclass(frozen=True)
class HistoryFix:
    id: int
    opponent_espn_id: str
    fighter_id: int | None = None  # guard of the DELETE
    opponent_fighter_id: int | None = None  # guard of the unlink


CORRECTIONS: tuple[Correction, ...] = (
    Correction(9015, "Farman Hasanov", (6, 0, 0), (6, 1, 0)),
    Correction(6670, "Andre Petroski", (13, 7, 0), (14, 7, 0)),
    Correction(
        6632, "Daniel Santos", (14, 3, 0), (15, 3, 0),
        old_espn_id="5362737", new_espn_id="4881997",
    ),
)

HISTORY_DELETE = HistoryFix(8810, opponent_espn_id="5362725", fighter_id=6632)
HISTORY_UNLINK = HistoryFix(14391, opponent_espn_id="5362737", opponent_fighter_id=6632)

_IDS = [c.fighter_id for c in CORRECTIONS]
_HISTORY_IDS = [HISTORY_DELETE.id, HISTORY_UNLINK.id]

FIGHTER_COLUMNS = (
    "id", "name", "wins", "losses", "draws", "espn_id", "espn_history_checked_at", "updated_at",
)
HISTORY_COLUMNS = (
    "id", "fighter_id", "espn_competition_id", "espn_event_id", "league_id", "promotion",
    "event_name", "event_date", "opponent_name", "opponent_espn_id", "opponent_fighter_id",
    "result", "method", "end_round", "end_time", "is_title_fight", "created_at", "updated_at",
)

_FIGHTERS_SQL = (
    "SELECT " + ", ".join(FIGHTER_COLUMNS) + " FROM fighters WHERE id = ANY(%(ids)s) ORDER BY id"
)
_HISTORY_SQL = (
    "SELECT " + ", ".join(HISTORY_COLUMNS)
    + " FROM fight_history_espn WHERE id = ANY(%(ids)s) ORDER BY id"
)

# get_espn_id_to_fighter_map() links rivals by espn_id AND by the legacy
# source='espn' + source_id: the new id must be free in both.
_ESPN_OWNER_SQL = """
    SELECT id, name
    FROM fighters
    WHERE (espn_id = %(espn_id)s OR (source = 'espn' AND source_id = %(espn_id)s))
      AND NOT (id = ANY(%(ids)s))
"""

_RECORD_UPDATE_SQL = (
    "UPDATE fighters"
    " SET wins = %(new_wins)s, losses = %(new_losses)s, draws = %(new_draws)s, updated_at = NOW()"
    " WHERE id = %(id)s"
    " AND wins = %(old_wins)s AND losses = %(old_losses)s AND draws = %(old_draws)s"
    " RETURNING id"
)
_ESPN_UPDATE_SQL = (
    "UPDATE fighters"
    " SET espn_id = %(new_espn_id)s, espn_history_checked_at = NULL, updated_at = NOW()"
    " WHERE id = %(id)s AND espn_id = %(old_espn_id)s"
    " RETURNING id"
)
_HISTORY_DELETE_SQL = (
    "DELETE FROM fight_history_espn"
    " WHERE id = %(id)s AND fighter_id = %(fighter_id)s AND opponent_espn_id = %(opponent_espn_id)s"
    " RETURNING id"
)
_HISTORY_UNLINK_SQL = (
    "UPDATE fight_history_espn SET opponent_fighter_id = NULL, updated_at = NOW()"
    " WHERE id = %(id)s"
    " AND opponent_espn_id = %(opponent_espn_id)s AND opponent_fighter_id = %(opponent_fighter_id)s"
    " RETURNING id"
)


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


# --------------------------------------------------------------------------- reading
@dataclass
class Snapshot:
    fighters: dict[int, dict]
    history: dict[int, dict]


def _read(cur, for_update: bool = False) -> Snapshot:
    lock = " FOR UPDATE" if for_update else ""
    cur.execute(_FIGHTERS_SQL + lock, {"ids": _IDS})
    fighters = {int(r[0]): dict(zip(FIGHTER_COLUMNS, r)) for r in cur.fetchall()}
    cur.execute(_HISTORY_SQL + lock, {"ids": _HISTORY_IDS})
    history = {int(r[0]): dict(zip(HISTORY_COLUMNS, r)) for r in cur.fetchall()}
    return Snapshot(fighters, history)


def _wld(row: dict) -> tuple:
    return (row["wins"], row["losses"], row["draws"])


def _fmt(rec: tuple) -> str:
    return "-".join(str(x) for x in rec)


# --------------------------------------------------------------------------- planning
@dataclass(frozen=True)
class Part:
    """One independent piece of the fix: its state and how to write it."""

    key: str
    label: str
    state: str  # "pending" | "done" | "mismatch"
    problem: str = ""
    sql: str = ""
    params: dict | None = None


def _record_part(c: Correction, row: dict | None) -> Part:
    key = "record:%s" % c.fighter_id
    if row is None:
        return Part(key, "", "mismatch", "id=%s (%s) no existe" % (c.fighter_id, c.name))
    if row["name"] != c.name:
        return Part(key, "", "mismatch", "id=%s se llama %r, se esperaba %r" % (c.fighter_id, row["name"], c.name))
    label = "id=%-5s %-16s %s  ->  %s" % (c.fighter_id, c.name, _fmt(_wld(row)), _fmt(c.new))
    if _wld(row) == c.new:
        return Part(key, label, "done")
    if _wld(row) != c.old:
        return Part(
            key, label, "mismatch",
            "id=%s (%s) tiene %s; se esperaba %s (o ya %s)"
            % (c.fighter_id, c.name, _fmt(_wld(row)), _fmt(c.old), _fmt(c.new)),
        )
    params = {
        "id": c.fighter_id,
        "new_wins": c.new[0], "new_losses": c.new[1], "new_draws": c.new[2],
        "old_wins": c.old[0], "old_losses": c.old[1], "old_draws": c.old[2],
    }
    return Part(key, label, "pending", sql=_RECORD_UPDATE_SQL, params=params)


def _espn_part(cur, c: Correction, row: dict | None) -> Part:
    key = "espn:%s" % c.fighter_id
    if row is None or row["name"] != c.name:
        return Part(key, "", "mismatch", "id=%s (%s) no está o no cuadra" % (c.fighter_id, c.name))
    label = "id=%-5s %-16s espn_id %s  ->  %s  (espn_history_checked_at -> NULL)" % (
        c.fighter_id, c.name, row["espn_id"], c.new_espn_id,
    )
    if row["espn_id"] == c.new_espn_id:
        return Part(key, label, "done")
    if row["espn_id"] != c.old_espn_id:
        return Part(
            key, label, "mismatch",
            "id=%s (%s) tiene espn_id=%s; se esperaba %s (o ya %s)"
            % (c.fighter_id, c.name, row["espn_id"], c.old_espn_id, c.new_espn_id),
        )
    cur.execute(_ESPN_OWNER_SQL, {"espn_id": c.new_espn_id, "ids": _IDS})
    owners = cur.fetchall()
    if owners:
        return Part(
            key, label, "mismatch",
            "; ".join("el espn_id %s ya lo tiene id=%s (%s)" % (c.new_espn_id, i, n) for i, n in owners),
        )
    params = {"id": c.fighter_id, "old_espn_id": c.old_espn_id, "new_espn_id": c.new_espn_id}
    return Part(key, label, "pending", sql=_ESPN_UPDATE_SQL, params=params)


def _delete_part(h: HistoryFix, row: dict | None) -> Part:
    key = "delete:%s" % h.id
    label = "fight_history_espn id=%s (fighter_id=%s, rival espn %s): BORRAR" % (
        h.id, h.fighter_id, h.opponent_espn_id,
    )
    if row is None:
        return Part(key, label, "done")
    if row["fighter_id"] != h.fighter_id or row["opponent_espn_id"] != h.opponent_espn_id:
        return Part(
            key, label, "mismatch",
            "fight_history_espn id=%s tiene fighter_id=%s opponent_espn_id=%s; se esperaba %s / %s"
            % (h.id, row["fighter_id"], row["opponent_espn_id"], h.fighter_id, h.opponent_espn_id),
        )
    params = {"id": h.id, "fighter_id": h.fighter_id, "opponent_espn_id": h.opponent_espn_id}
    return Part(key, label, "pending", sql=_HISTORY_DELETE_SQL, params=params)


def _unlink_part(h: HistoryFix, row: dict | None) -> Part:
    key = "unlink:%s" % h.id
    label = "fight_history_espn id=%s (rival espn %s): opponent_fighter_id %s  ->  NULL" % (
        h.id, h.opponent_espn_id, h.opponent_fighter_id,
    )
    if row is None:
        return Part(key, label, "mismatch", "fight_history_espn id=%s no existe" % h.id)
    if row["opponent_espn_id"] != h.opponent_espn_id:
        return Part(
            key, label, "mismatch",
            "fight_history_espn id=%s tiene opponent_espn_id=%s; se esperaba %s"
            % (h.id, row["opponent_espn_id"], h.opponent_espn_id),
        )
    if row["opponent_fighter_id"] is None:
        return Part(key, label, "done")
    if row["opponent_fighter_id"] != h.opponent_fighter_id:
        return Part(
            key, label, "mismatch",
            "fight_history_espn id=%s tiene opponent_fighter_id=%s; se esperaba %s (o ya NULL)"
            % (h.id, row["opponent_fighter_id"], h.opponent_fighter_id),
        )
    params = {"id": h.id, "opponent_espn_id": h.opponent_espn_id, "opponent_fighter_id": h.opponent_fighter_id}
    return Part(key, label, "pending", sql=_HISTORY_UNLINK_SQL, params=params)


def plan(cur, snap: Snapshot) -> list[Part]:
    parts = [_record_part(c, snap.fighters.get(c.fighter_id)) for c in CORRECTIONS]
    for c in CORRECTIONS:
        if c.new_espn_id is not None:
            parts.append(_espn_part(cur, c, snap.fighters.get(c.fighter_id)))
    parts.append(_delete_part(HISTORY_DELETE, snap.history.get(HISTORY_DELETE.id)))
    parts.append(_unlink_part(HISTORY_UNLINK, snap.history.get(HISTORY_UNLINK.id)))
    return parts


def _problems(parts: list[Part]) -> list[str]:
    return [p.problem for p in parts if p.state == "mismatch"]


def _pending(parts: list[Part]) -> list[Part]:
    return [p for p in parts if p.state == "pending"]


def _print_plan(parts: list[Part]) -> None:
    for p in parts:
        mark = "PENDIENTE" if p.state == "pending" else "ya hecho "
        print("  [%s] %s" % (mark, p.label))


# --------------------------------------------------------------------------- writing
def _json_default(value):
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()
    raise TypeError("no se sabe guardar %r" % (value,))


def _write_backup(backup_dir: str, snap: Snapshot, parts: list[Part]) -> str:
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = os.path.join(backup_dir, "backup_corregir_records_2026_12_15_%s.json" % stamp)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "taken_at": stamp,
                "pending": [p.key for p in _pending(parts)],
                "fighters": [snap.fighters[i] for i in sorted(snap.fighters)],
                "fight_history_espn": [snap.history[i] for i in sorted(snap.history)],
            },
            fh, ensure_ascii=False, indent=1, default=_json_default,
        )
    return path


def _apply(conn, backup_dir: str) -> int:
    """One transaction: lock, re-plan, back up, guarded writes, re-check, commit."""
    try:
        cur = conn.cursor()
        snap = _read(cur, for_update=True)
        parts = plan(cur, snap)
        problems = _problems(parts)
        if problems:
            conn.rollback()
            print("NO CUADRA al bloquear las filas. Nada escrito.")
            for p in problems:
                print("  -", p)
            return 1
        todo = _pending(parts)
        if not todo:
            conn.rollback()
            print("Nada que hacer: ya estaba todo corregido al bloquear las filas.")
            return 0

        path = _write_backup(backup_dir, snap, parts)
        print("copia de las filas que se tocan ->", path)

        for p in todo:
            cur.execute(p.sql, p.params)
            if cur.rowcount != 1:
                conn.rollback()
                print(
                    "NO CUADRA: %s tocó %s filas. Deshecho todo, nada escrito." % (p.key, cur.rowcount)
                )
                return 1

        after_snap = _read(cur)
        after = plan(cur, after_snap)
        espn_done_now = any(p.key.startswith("espn:") for p in todo)
        checked_ok = not espn_done_now or all(
            after_snap.fighters[c.fighter_id]["espn_history_checked_at"] is None
            for c in CORRECTIONS if c.new_espn_id
        )
        if any(p.state != "done" for p in after) or not checked_ok:
            conn.rollback()
            print("NO CUADRA la comprobación final. Deshecho todo, nada escrito.")
            return 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    print()
    print("ESCRITO (%s cambios). Comprobación en caliente:" % len(todo))
    for c in CORRECTIONS:
        row = after_snap.fighters[c.fighter_id]
        print(
            "  id=%-5s %-16s %s  espn_id=%s  espn_history_checked_at=%s"
            % (c.fighter_id, c.name, _fmt(_wld(row)), row["espn_id"], row["espn_history_checked_at"])
        )
    for hid in _HISTORY_IDS:
        row = after_snap.history.get(hid)
        if row is None:
            print("  fight_history_espn id=%s: borrada" % hid)
        else:
            print("  fight_history_espn id=%s: opponent_fighter_id=%s" % (hid, row["opponent_fighter_id"]))
    return 0


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Corrige 3 récords desfasados y el historial ESPN de Daniel Santos (15-dic-2026)."
    )
    parser.add_argument("--apply", action="store_true", help="escribe de verdad (DATABASE_URL_OWNER)")
    parser.add_argument("--backup-dir", help="carpeta donde dejar la copia JSON de las filas que se tocan")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    if args.apply:
        if not args.backup_dir:
            raise SystemExit("--apply necesita --backup-dir. No se ha escrito nada.")
        owner_dsn = _dsn(owner=True)  # fail before touching anything

    conn = _connect(_dsn(owner=False), readonly=True)
    try:
        cur = conn.cursor()
        parts = plan(cur, _read(cur))
    finally:
        conn.close()

    problems = _problems(parts)
    if problems:
        print("NO CUADRA. Nada escrito.")
        for p in problems:
            print("  -", p)
        return 1
    if not _pending(parts):
        print("Nada que hacer: los tres récords y el historial de Santos ya están corregidos.")
        return 0

    print("Antes  ->  después")
    _print_plan(parts)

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
