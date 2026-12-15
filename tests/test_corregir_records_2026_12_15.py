# -*- coding: utf-8 -*-
"""One-off fix of three stale fighter records [C1], 15-dic-2026.

WHAT THIS PINS. `scripts/corregir_records_2026_12_15.py` fixes, by id:

  * 9015 Farman Hasanov   6-0-0  -> 6-1-0
  * 6670 Andre Petroski  13-7-0  -> 14-7-0
  * 6632 Daniel Santos   14-3-0  -> 15-3-0, and espn_id 5362737 -> 4881997
    (5362737 is a different Daniel Santos, "Dansan", 0-1-0 welterweight;
    4881997 is "Willycat", featherweight, born 12-mar-1995 like our row).

The nets:
  1. without --apply it only reads (read-only connection, zero UPDATEs);
  2. with --apply it backs up the OLD values to JSON BEFORE writing, writes the
     three rows in ONE transaction and commits once;
  3. every UPDATE is guarded by the old values (and Santos's old espn_id);
  4. if anything does not match the expected old state, NOTHING is written;
  5. a re-run over an already fixed base is a no-op;
  6. --apply needs DATABASE_URL_OWNER and a --backup-dir.

NO NETWORK, NO POSTGRES: the connection is a small in-memory fake. A test run
that opens a socket to Neon with a .env in front writes to PRODUCTION (it
happened).
"""

from __future__ import annotations

import json

import pytest

from scripts import corregir_records_2026_12_15 as cr


# --------------------------------------------------------------------------- fake DB
class FakeFighters:
    """In-memory `fighters` that answers exactly the SQL the script runs."""

    def __init__(self, rows):
        self.rows = {r["id"]: dict(r) for r in rows}
        self.update_calls = 0
        self.fail_update_for: int | None = None

    def execute(self, sql, params):
        norm = " ".join(sql.split()).upper()
        if norm.startswith("UPDATE FIGHTERS"):
            self.update_calls += 1
            row = self.rows.get(params["id"])
            if row is None or params["id"] == self.fail_update_for:
                return []
            if (row["wins"], row["losses"], row["draws"]) != (
                params["old_wins"],
                params["old_losses"],
                params["old_draws"],
            ):
                return []
            if "old_espn_id" in params and row["espn_id"] != params["old_espn_id"]:
                return []
            row["wins"], row["losses"], row["draws"] = (
                params["new_wins"],
                params["new_losses"],
                params["new_draws"],
            )
            if "new_espn_id" in params:
                row["espn_id"] = params["new_espn_id"]
            return [(row["id"],)]
        if "WHERE ESPN_ID =" in norm:
            return [
                (r["id"], r["name"])
                for r in self.rows.values()
                if r["espn_id"] == params["espn_id"] and r["id"] not in params["ids"]
            ]
        if "FROM FIGHTERS" in norm:
            return [
                (r["id"], r["name"], r["wins"], r["losses"], r["draws"], r["espn_id"])
                for i, r in sorted(self.rows.items())
                if i in params["ids"]
            ]
        raise AssertionError(f"unexpected SQL: {sql}")


class FakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self._result = []

    def execute(self, sql, params=None):
        self._conn.log.append((sql, params))
        if self._conn.closed:
            raise AssertionError("cursor used on a closed connection")
        self._result = self._conn.db.execute(sql, params or {})

    def fetchall(self):
        return list(self._result)

    def fetchone(self):
        return self._result[0] if self._result else None

    @property
    def rowcount(self):
        return len(self._result)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, db, readonly):
        self.db = db
        self.readonly = readonly
        self.log: list = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        # What the base looked like the moment commit() ran (None = never).
        self.state_at_commit = None

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1
        self.state_at_commit = {i: dict(r) for i, r in self.db.rows.items()}

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


OLD_ROWS = [
    {"id": 6632, "name": "Daniel Santos", "wins": 14, "losses": 3, "draws": 0, "espn_id": "5362737"},
    {"id": 6670, "name": "Andre Petroski", "wins": 13, "losses": 7, "draws": 0, "espn_id": "4697476"},
    {"id": 9015, "name": "Farman Hasanov", "wins": 6, "losses": 0, "draws": 0, "espn_id": "5350562"},
]


def _wire(monkeypatch, rows=None, owner=True):
    db = FakeFighters(rows if rows is not None else OLD_ROWS)
    conns: list[FakeConn] = []

    def fake_connect(dsn, readonly):
        conn = FakeConn(db, readonly)
        conn.dsn = dsn
        conns.append(conn)
        return conn

    monkeypatch.setattr(cr, "_connect", fake_connect)
    monkeypatch.setattr(cr, "_env_file_value", lambda key: None)
    monkeypatch.setenv("DATABASE_URL", "postgres://readonly@fake/db")
    if owner:
        monkeypatch.setenv("DATABASE_URL_OWNER", "postgres://owner@fake/db")
    else:
        monkeypatch.delenv("DATABASE_URL_OWNER", raising=False)
    return db, conns


def _updates(conns):
    return [
        (sql, params)
        for c in conns
        for sql, params in c.log
        if " ".join(sql.split()).upper().startswith("UPDATE")
    ]


def _record(db, fid):
    r = db.rows[fid]
    return (r["wins"], r["losses"], r["draws"])


# --------------------------------------------------------------------------- tests
def test_targets_are_the_three_agreed_fixes():
    by_id = {c.fighter_id: c for c in cr.CORRECTIONS}
    assert set(by_id) == {9015, 6670, 6632}
    assert (by_id[9015].old, by_id[9015].new) == ((6, 0, 0), (6, 1, 0))
    assert (by_id[6670].old, by_id[6670].new) == ((13, 7, 0), (14, 7, 0))
    assert (by_id[6632].old, by_id[6632].new) == ((14, 3, 0), (15, 3, 0))
    assert (by_id[6632].old_espn_id, by_id[6632].new_espn_id) == ("5362737", "4881997")
    assert by_id[9015].new_espn_id is None and by_id[6670].new_espn_id is None


def test_dry_run_reads_only_and_prints_before_after(monkeypatch, capsys, tmp_path):
    db, conns = _wire(monkeypatch)
    assert cr.main(["--backup-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert _updates(conns) == []
    assert all(c.readonly for c in conns)
    assert all(c.commits == 0 for c in conns)
    assert list(tmp_path.iterdir()) == []  # no backup on a dry run
    assert _record(db, 9015) == (6, 0, 0)
    for text in ("6-0-0", "6-1-0", "13-7-0", "14-7-0", "14-3-0", "15-3-0", "5362737", "4881997"):
        assert text in out
    assert "ENSAYO" in out


def test_apply_backs_up_then_writes_all_three_in_one_commit(monkeypatch, tmp_path):
    db, conns = _wire(monkeypatch)
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 0

    writers = [c for c in conns if not c.readonly]
    assert len(writers) == 1 and writers[0].dsn == "postgres://owner@fake/db"
    assert writers[0].commits == 1
    assert writers[0].state_at_commit[9015]["wins"] == 6
    assert _record(db, 9015) == (6, 1, 0)
    assert _record(db, 6670) == (14, 7, 0)
    assert _record(db, 6632) == (15, 3, 0)
    assert db.rows[6632]["espn_id"] == "4881997"
    assert db.rows[6670]["espn_id"] == "4697476"  # untouched
    assert db.rows[9015]["espn_id"] == "5350562"  # untouched

    backups = list(tmp_path.glob("*.json"))
    assert len(backups) == 1
    saved = json.loads(backups[0].read_text(encoding="utf-8"))
    old = {r["id"]: r for r in saved["rows"]}
    assert (old[9015]["wins"], old[9015]["losses"], old[9015]["draws"]) == (6, 0, 0)
    assert (old[6670]["wins"], old[6670]["losses"], old[6670]["draws"]) == (13, 7, 0)
    assert old[6632]["espn_id"] == "5362737"


def test_backup_is_written_before_any_update(monkeypatch, tmp_path):
    db, conns = _wire(monkeypatch)
    seen_at_first_update = []
    original = db.execute

    def spy(sql, params):
        if " ".join(sql.split()).upper().startswith("UPDATE") and not seen_at_first_update:
            seen_at_first_update.append(len(list(tmp_path.glob("*.json"))))
        return original(sql, params)

    db.execute = spy
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 0
    assert seen_at_first_update == [1]


def test_every_update_is_guarded_by_the_old_values(monkeypatch, tmp_path):
    db, conns = _wire(monkeypatch)
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 0
    ups = _updates(conns)
    assert len(ups) == 3
    for sql, params in ups:
        norm = " ".join(sql.split()).lower()
        assert "where id = %(id)s" in norm
        assert "wins = %(old_wins)s" in norm
        assert "losses = %(old_losses)s" in norm
        assert "draws = %(old_draws)s" in norm
    santos = [(s, p) for s, p in ups if p["id"] == 6632][0]
    assert "espn_id = %(old_espn_id)s" in " ".join(santos[0].split()).lower()
    assert santos[1]["old_espn_id"] == "5362737"


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda rows: rows[1].update(wins=14), id="petroski-already-changed"),
        pytest.param(lambda rows: rows[2].update(losses=2), id="hasanov-unexpected"),
        pytest.param(lambda rows: rows[0].update(espn_id="9999999"), id="santos-espn-id-changed"),
        pytest.param(lambda rows: rows.pop(2), id="fighter-missing"),
        pytest.param(lambda rows: rows[0].update(name="Daniel Silva"), id="name-mismatch"),
        pytest.param(
            lambda rows: rows.append(
                {"id": 7777, "name": "Other", "wins": 1, "losses": 0, "draws": 0, "espn_id": "4881997"}
            ),
            id="new-espn-id-taken",
        ),
    ],
)
def test_any_mismatch_writes_nothing(monkeypatch, tmp_path, capsys, mutate):
    rows = [dict(r) for r in OLD_ROWS]
    mutate(rows)
    db, conns = _wire(monkeypatch, rows=rows)
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 1
    assert _updates(conns) == []
    assert all(c.commits == 0 for c in conns)
    assert list(tmp_path.iterdir()) == []
    assert "NO CUADRA" in capsys.readouterr().out


def test_failed_guarded_update_rolls_back_everything(monkeypatch, tmp_path):
    """Race: the row changed between the check and the UPDATE (rowcount 0)."""
    db, conns = _wire(monkeypatch)
    db.fail_update_for = 6632
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 1
    writer = [c for c in conns if not c.readonly][0]
    assert writer.commits == 0
    assert writer.rollbacks >= 1


def test_already_fixed_is_a_noop(monkeypatch, tmp_path, capsys):
    fixed = [
        {"id": 6632, "name": "Daniel Santos", "wins": 15, "losses": 3, "draws": 0, "espn_id": "4881997"},
        {"id": 6670, "name": "Andre Petroski", "wins": 14, "losses": 7, "draws": 0, "espn_id": "4697476"},
        {"id": 9015, "name": "Farman Hasanov", "wins": 6, "losses": 1, "draws": 0, "espn_id": "5350562"},
    ]
    db, conns = _wire(monkeypatch, rows=fixed)
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 0
    assert _updates(conns) == []
    assert not [c for c in conns if not c.readonly]  # never opened a writer
    assert "ya" in capsys.readouterr().out.lower()


def test_apply_without_owner_key_aborts_before_connecting(monkeypatch, tmp_path):
    db, conns = _wire(monkeypatch, owner=False)
    with pytest.raises(SystemExit):
        cr.main(["--apply", "--backup-dir", str(tmp_path)])
    assert not [c for c in conns if not c.readonly]
    assert db.update_calls == 0


def test_apply_without_backup_dir_aborts(monkeypatch):
    db, conns = _wire(monkeypatch)
    with pytest.raises(SystemExit):
        cr.main(["--apply"])
    assert db.update_calls == 0
