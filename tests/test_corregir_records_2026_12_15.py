# -*- coding: utf-8 -*-
"""One-off fix of three stale fighter records [C1] + Santos's ESPN history [C1b],
15-dic-2026.

WHAT THIS PINS. `scripts/corregir_records_2026_12_15.py` fixes, by id:

  * 9015 Farman Hasanov   6-0-0  -> 6-1-0
  * 6670 Andre Petroski  13-7-0  -> 14-7-0
  * 6632 Daniel Santos   14-3-0  -> 15-3-0, and espn_id 5362737 -> 4881997
    (5362737 is a different Daniel Santos, "Dansan", 0-1-0 welterweight;
    4881997 is "Willycat", featherweight, born 12-mar-1995 like our row),
    with espn_history_checked_at -> NULL so the Tuesday cron re-sweeps him.
  * fight_history_espn 8810 (Dansan's loss to Jefferson Nascimento, filed under
    our 6632) is DELETED, only if fighter_id=6632 and opponent_espn_id=5362725.
  * fight_history_espn 14391 (Nascimento's win over Dansan, linked to our 6632)
    gets opponent_fighter_id=NULL, only if opponent_espn_id=5362737 and
    opponent_fighter_id=6632.

The nets:
  1. without --apply it only reads (read-only connection, zero writes);
  2. with --apply it backs up EVERY row it may touch to JSON BEFORE writing, and
     writes everything in ONE transaction, committed once;
  3. every write is guarded by the old values;
  4. if anything does not match an expected state, NOTHING is written;
  5. order with C2 does not matter: a record C2 already moved to its new value
     counts as done, and the rest still goes ahead;
  6. a re-run over an already fixed base is a no-op;
  7. --apply needs DATABASE_URL_OWNER and a --backup-dir.

NO NETWORK, NO POSTGRES: the connection is a small in-memory fake that models
transactions (rollback and close-without-commit restore the state). A test run
that opens a socket to Neon with a .env in front writes to PRODUCTION (it
happened).
"""

from __future__ import annotations

import copy
import datetime as dt
import json

import pytest

from scripts import corregir_records_2026_12_15 as cr


def _norm(sql: str) -> str:
    return " ".join(sql.split()).upper()


# --------------------------------------------------------------------------- fake DB
class FakeDB:
    """In-memory `fighters` + `fight_history_espn` that answer exactly the SQL
    the script runs. Shared by every connection, like the real base."""

    def __init__(self, fighters, history):
        self.fighters = {r["id"]: dict(r) for r in fighters}
        self.history = {r["id"]: dict(r) for r in history}
        self.write_calls = 0
        # Predicate (norm_sql, params) -> True makes that write hit 0 rows,
        # as if the row changed between the check and the write.
        self.fail_write = None

    def snapshot(self):
        return copy.deepcopy((self.fighters, self.history))

    def restore(self, snap):
        self.fighters, self.history = copy.deepcopy(snap)

    def execute(self, sql, params):
        norm = _norm(sql)
        if norm.startswith(("UPDATE", "DELETE", "INSERT")):
            self.write_calls += 1
            if self.fail_write is not None and self.fail_write(norm, params):
                return []
            return self._write(norm, params)
        if "FROM FIGHTERS" in norm and "ESPN_ID = %(ESPN_ID)S" in norm:
            return [
                (r["id"], r["name"])
                for r in self.fighters.values()
                if (
                    r.get("espn_id") == params["espn_id"]
                    or (r.get("source") == "espn" and r.get("source_id") == params["espn_id"])
                )
                and r["id"] not in params["ids"]
            ]
        if "FROM FIGHTERS" in norm:
            return [
                tuple(r.get(c) for c in cr.FIGHTER_COLUMNS)
                for i, r in sorted(self.fighters.items())
                if i in params["ids"]
            ]
        if "FROM FIGHT_HISTORY_ESPN" in norm:
            return [
                tuple(r.get(c) for c in cr.HISTORY_COLUMNS)
                for i, r in sorted(self.history.items())
                if i in params["ids"]
            ]
        raise AssertionError(f"unexpected SQL: {sql}")

    def _write(self, norm, p):
        if norm.startswith("UPDATE FIGHTERS SET WINS"):
            r = self.fighters.get(p["id"])
            if r is None or (r["wins"], r["losses"], r["draws"]) != (
                p["old_wins"], p["old_losses"], p["old_draws"]
            ):
                return []
            r["wins"], r["losses"], r["draws"] = p["new_wins"], p["new_losses"], p["new_draws"]
            r["updated_at"] = "NOW"
            return [(r["id"],)]
        if norm.startswith("UPDATE FIGHTERS SET ESPN_ID"):
            r = self.fighters.get(p["id"])
            if r is None or r.get("espn_id") != p["old_espn_id"]:
                return []
            assert "ESPN_HISTORY_CHECKED_AT = NULL" in norm
            r["espn_id"] = p["new_espn_id"]
            r["espn_history_checked_at"] = None
            r["updated_at"] = "NOW"
            return [(r["id"],)]
        if norm.startswith("DELETE FROM FIGHT_HISTORY_ESPN"):
            r = self.history.get(p["id"])
            if r is None or r["fighter_id"] != p["fighter_id"] or r["opponent_espn_id"] != p["opponent_espn_id"]:
                return []
            del self.history[p["id"]]
            return [(p["id"],)]
        if norm.startswith("UPDATE FIGHT_HISTORY_ESPN SET OPPONENT_FIGHTER_ID = NULL"):
            r = self.history.get(p["id"])
            if (
                r is None
                or r["opponent_espn_id"] != p["opponent_espn_id"]
                or r["opponent_fighter_id"] != p["opponent_fighter_id"]
            ):
                return []
            r["opponent_fighter_id"] = None
            r["updated_at"] = "NOW"
            return [(p["id"],)]
        raise AssertionError(f"unexpected write: {norm}")


class FakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self._result = []

    def execute(self, sql, params=None):
        self._conn.execute(sql, params or {})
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
    """psycopg2-like: a transaction opens on the first statement; rollback() and
    close() without commit() undo it; a read-only session refuses writes."""

    def __init__(self, db, readonly):
        self.db = db
        self.readonly = readonly
        self.log: list = []
        self.commits = 0
        self.closed = False
        self._tx_snapshot = None

    def execute(self, sql, params):
        if self.closed:
            raise AssertionError("cursor used on a closed connection")
        self.log.append((sql, params))
        if self.readonly and _norm(sql).startswith(("UPDATE", "DELETE", "INSERT")):
            raise AssertionError("write on a read-only session")
        if self._tx_snapshot is None:
            self._tx_snapshot = self.db.snapshot()

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1
        self._tx_snapshot = None

    def rollback(self):
        if self._tx_snapshot is not None:
            self.db.restore(self._tx_snapshot)
        self._tx_snapshot = None

    def close(self):
        self.rollback()
        self.closed = True


T0 = dt.datetime(2026, 9, 29, 13, 48, 4, tzinfo=dt.timezone.utc)

OLD_FIGHTERS = [
    {"id": 6632, "name": "Daniel Santos", "wins": 14, "losses": 3, "draws": 0, "espn_id": "5362737",
     "espn_history_checked_at": T0, "updated_at": T0, "source": "ufcstats", "source_id": "/f/b67d"},
    {"id": 6670, "name": "Andre Petroski", "wins": 13, "losses": 7, "draws": 0, "espn_id": "4697476",
     "espn_history_checked_at": T0, "updated_at": T0, "source": "ufcstats", "source_id": "/f/5f61"},
    {"id": 9015, "name": "Farman Hasanov", "wins": 6, "losses": 0, "draws": 0, "espn_id": "5350562",
     "espn_history_checked_at": T0, "updated_at": T0, "source": "espn", "source_id": "5350562"},
]

_MAC1 = {
    "espn_competition_id": "401878090", "espn_event_id": "600060371", "league_id": "3359",
    "promotion": "Martial Arts Championship",
    "event_name": "Martial Arts Championship 1: Vieira vs. Bufalo",
    "event_date": dt.date(2020, 1, 19), "method": "KO/TKO", "end_round": 3, "end_time": "4:23",
    "is_title_fight": False, "created_at": T0, "updated_at": T0,
}
OLD_HISTORY = [
    dict(_MAC1, id=8810, fighter_id=6632, opponent_name="Jefferson Nascimento",
         opponent_espn_id="5362725", opponent_fighter_id=9029, result="loss"),
    dict(_MAC1, id=14391, fighter_id=9029, opponent_name="Daniel Santos",
         opponent_espn_id="5362737", opponent_fighter_id=6632, result="win"),
]


def _fighters(**changes):
    """OLD_FIGHTERS with per-id changes: _fighters(f9015={"losses": 1})."""
    rows = [dict(r) for r in OLD_FIGHTERS]
    for r in rows:
        r.update(changes.get("f%s" % r["id"], {}))
    return rows


def _history(**changes):
    rows = [dict(r) for r in OLD_HISTORY]
    for r in rows:
        r.update(changes.get("h%s" % r["id"], {}))
    return rows


def _wire(monkeypatch, fighters=None, history=None, owner=True):
    db = FakeDB(
        fighters if fighters is not None else OLD_FIGHTERS,
        history if history is not None else OLD_HISTORY,
    )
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


def _writes(conns):
    return [
        (sql, params)
        for c in conns
        for sql, params in c.log
        if _norm(sql).startswith(("UPDATE", "DELETE", "INSERT"))
    ]


def _record(db, fid):
    r = db.fighters[fid]
    return (r["wins"], r["losses"], r["draws"])


def _assert_fully_fixed(db):
    assert _record(db, 9015) == (6, 1, 0)
    assert _record(db, 6670) == (14, 7, 0)
    assert _record(db, 6632) == (15, 3, 0)
    assert db.fighters[6632]["espn_id"] == "4881997"
    assert db.fighters[6632]["espn_history_checked_at"] is None
    assert 8810 not in db.history
    assert db.history[14391]["opponent_fighter_id"] is None
    assert db.history[14391]["opponent_espn_id"] == "5362737"  # only the link goes


# --------------------------------------------------------------------------- tests
def test_targets_are_the_three_agreed_fixes():
    by_id = {c.fighter_id: c for c in cr.CORRECTIONS}
    assert set(by_id) == {9015, 6670, 6632}
    assert (by_id[9015].old, by_id[9015].new) == ((6, 0, 0), (6, 1, 0))
    assert (by_id[6670].old, by_id[6670].new) == ((13, 7, 0), (14, 7, 0))
    assert (by_id[6632].old, by_id[6632].new) == ((14, 3, 0), (15, 3, 0))
    assert (by_id[6632].old_espn_id, by_id[6632].new_espn_id) == ("5362737", "4881997")
    assert by_id[9015].new_espn_id is None and by_id[6670].new_espn_id is None


def test_history_targets_are_the_agreed_rows():
    assert (cr.HISTORY_DELETE.id, cr.HISTORY_DELETE.fighter_id, cr.HISTORY_DELETE.opponent_espn_id) == (
        8810, 6632, "5362725",
    )
    assert (
        cr.HISTORY_UNLINK.id, cr.HISTORY_UNLINK.opponent_espn_id, cr.HISTORY_UNLINK.opponent_fighter_id,
    ) == (14391, "5362737", 6632)


def test_dry_run_reads_only_and_prints_before_after(monkeypatch, capsys, tmp_path):
    db, conns = _wire(monkeypatch)
    before = db.snapshot()
    assert cr.main(["--backup-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert _writes(conns) == []
    assert all(c.readonly for c in conns)
    assert all(c.commits == 0 for c in conns)
    assert list(tmp_path.iterdir()) == []  # no backup on a dry run
    assert db.snapshot() == before
    for text in ("6-0-0", "6-1-0", "13-7-0", "14-7-0", "14-3-0", "15-3-0", "5362737", "4881997",
                 "8810", "14391", "espn_history_checked_at"):
        assert text in out
    assert "ENSAYO" in out


def test_apply_backs_up_then_writes_everything_in_one_commit(monkeypatch, tmp_path):
    db, conns = _wire(monkeypatch)
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 0

    writers = [c for c in conns if not c.readonly]
    assert len(writers) == 1 and writers[0].dsn == "postgres://owner@fake/db"
    assert writers[0].commits == 1
    _assert_fully_fixed(db)
    assert db.fighters[6670]["espn_id"] == "4697476"  # untouched
    assert db.fighters[9015]["espn_id"] == "5350562"  # untouched
    assert db.fighters[9015]["espn_history_checked_at"] == T0  # only Santos is re-swept

    backups = list(tmp_path.glob("*.json"))
    assert len(backups) == 1
    saved = json.loads(backups[0].read_text(encoding="utf-8"))
    old = {r["id"]: r for r in saved["fighters"]}
    assert set(old) == {6632, 6670, 9015}
    assert (old[9015]["wins"], old[9015]["losses"], old[9015]["draws"]) == (6, 0, 0)
    assert (old[6670]["wins"], old[6670]["losses"], old[6670]["draws"]) == (13, 7, 0)
    assert old[6632]["espn_id"] == "5362737"
    assert old[6632]["espn_history_checked_at"] == T0.isoformat()
    hist = {r["id"]: r for r in saved["fight_history_espn"]}
    assert set(hist) == {8810, 14391}
    # 8810 is deleted: the copy must be the whole row, enough to put it back.
    assert set(cr.HISTORY_COLUMNS) <= set(hist[8810])
    assert hist[8810]["event_date"] == "2020-01-19"
    assert hist[8810]["opponent_fighter_id"] == 9029
    assert hist[14391]["opponent_fighter_id"] == 6632


def test_backup_is_written_before_any_write(monkeypatch, tmp_path):
    db, conns = _wire(monkeypatch)
    seen_at_first_write = []
    original = db.execute

    def spy(sql, params):
        if _norm(sql).startswith(("UPDATE", "DELETE")) and not seen_at_first_write:
            seen_at_first_write.append(len(list(tmp_path.glob("*.json"))))
        return original(sql, params)

    db.execute = spy
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 0
    assert seen_at_first_write == [1]


def test_every_write_is_guarded_by_the_old_values(monkeypatch, tmp_path):
    db, conns = _wire(monkeypatch)
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 0
    ups = _writes(conns)
    assert len(ups) == 6  # 3 records + espn_id + delete 8810 + unlink 14391
    records = [(s, p) for s, p in ups if _norm(s).startswith("UPDATE FIGHTERS SET WINS")]
    assert len(records) == 3
    for sql, params in records:
        norm = " ".join(sql.split()).lower()
        assert "where id = %(id)s" in norm
        assert "wins = %(old_wins)s" in norm
        assert "losses = %(old_losses)s" in norm
        assert "draws = %(old_draws)s" in norm

    (espn_sql, espn_p), = [(s, p) for s, p in ups if _norm(s).startswith("UPDATE FIGHTERS SET ESPN_ID")]
    norm = " ".join(espn_sql.split()).lower()
    assert "espn_history_checked_at = null" in norm
    assert "where id = %(id)s and espn_id = %(old_espn_id)s" in norm
    assert (espn_p["id"], espn_p["old_espn_id"], espn_p["new_espn_id"]) == (6632, "5362737", "4881997")

    (del_sql, del_p), = [(s, p) for s, p in ups if _norm(s).startswith("DELETE")]
    norm = " ".join(del_sql.split()).lower()
    assert "where id = %(id)s and fighter_id = %(fighter_id)s and opponent_espn_id = %(opponent_espn_id)s" in norm
    assert (del_p["id"], del_p["fighter_id"], del_p["opponent_espn_id"]) == (8810, 6632, "5362725")

    (un_sql, un_p), = [(s, p) for s, p in ups if _norm(s).startswith("UPDATE FIGHT_HISTORY_ESPN")]
    norm = " ".join(un_sql.split()).lower()
    assert "opponent_espn_id = %(opponent_espn_id)s and opponent_fighter_id = %(opponent_fighter_id)s" in norm
    assert (un_p["id"], un_p["opponent_espn_id"], un_p["opponent_fighter_id"]) == (14391, "5362737", 6632)


@pytest.mark.parametrize(
    "fighters, history",
    [
        pytest.param(_fighters(f6670={"wins": 15}), None, id="petroski-unexpected"),
        pytest.param(_fighters(f9015={"losses": 2}), None, id="hasanov-unexpected"),
        pytest.param(_fighters(f6632={"espn_id": "9999999"}), None, id="santos-espn-id-changed"),
        pytest.param([r for r in _fighters() if r["id"] != 9015], None, id="fighter-missing"),
        pytest.param(_fighters(f6632={"name": "Daniel Silva"}), None, id="name-mismatch"),
        pytest.param(
            _fighters() + [{"id": 7777, "name": "Other", "wins": 1, "losses": 0, "draws": 0, "espn_id": "4881997"}],
            None, id="new-espn-id-taken",
        ),
        pytest.param(
            _fighters() + [{"id": 7778, "name": "Other", "wins": 1, "losses": 0, "draws": 0, "espn_id": None,
                            "source": "espn", "source_id": "4881997"}],
            None, id="new-espn-id-taken-as-source-id",
        ),
        pytest.param(None, _history(h8810={"fighter_id": 6633}), id="8810-other-fighter"),
        pytest.param(None, _history(h8810={"opponent_espn_id": "1111111"}), id="8810-other-opponent"),
        pytest.param(None, _history(h14391={"opponent_fighter_id": 6633}), id="14391-linked-elsewhere"),
        pytest.param(None, _history(h14391={"opponent_espn_id": "4881997"}), id="14391-other-opponent"),
        pytest.param(None, [r for r in _history() if r["id"] != 14391], id="14391-missing"),
    ],
)
def test_any_mismatch_writes_nothing(monkeypatch, tmp_path, capsys, fighters, history):
    db, conns = _wire(monkeypatch, fighters=fighters, history=history)
    before = db.snapshot()
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 1
    assert _writes(conns) == []
    assert all(c.commits == 0 for c in conns)
    assert list(tmp_path.iterdir()) == []
    assert db.snapshot() == before
    assert "NO CUADRA" in capsys.readouterr().out


def test_c2_fixed_hasanov_first_the_rest_still_goes(monkeypatch, tmp_path, capsys):
    """Codex [C1]: if C2 moved Hasanov to 6-1-0 first, C1 used to abort ("a
    medias") and Santos's espn_id stayed wrong. Now he counts as done."""
    db, conns = _wire(monkeypatch, fighters=_fighters(f9015={"losses": 1}))
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 0
    _assert_fully_fixed(db)
    assert not [p for s, p in _writes(conns) if p.get("id") == 9015]
    assert db.fighters[9015]["updated_at"] == T0  # not rewritten
    assert "ya" in capsys.readouterr().out.lower()


def test_c2_fixed_every_record_espn_and_history_still_go(monkeypatch, tmp_path):
    """C2 can move Santos to 15-3-0 from ufc.com, but never his espn_id."""
    db, conns = _wire(
        monkeypatch,
        fighters=_fighters(f9015={"losses": 1}, f6670={"wins": 14}, f6632={"wins": 15}),
    )
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 0
    _assert_fully_fixed(db)
    ups = _writes(conns)
    assert not [s for s, p in ups if _norm(s).startswith("UPDATE FIGHTERS SET WINS")]
    assert len(ups) == 3  # espn_id + delete 8810 + unlink 14391


def test_only_history_left_is_cleaned(monkeypatch, tmp_path):
    db, conns = _wire(
        monkeypatch,
        fighters=_fighters(
            f9015={"losses": 1}, f6670={"wins": 14},
            f6632={"wins": 15, "espn_id": "4881997", "espn_history_checked_at": None},
        ),
    )
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 0
    _assert_fully_fixed(db)
    assert len(_writes(conns)) == 2


def test_already_fixed_is_a_noop(monkeypatch, tmp_path, capsys):
    # After the fix the Tuesday cron re-sweeps Santos and stamps checked_at
    # again: still "done", it must not be nulled a second time.
    fixed = _fighters(
        f9015={"losses": 1}, f6670={"wins": 14},
        f6632={"wins": 15, "espn_id": "4881997", "espn_history_checked_at": T0},
    )
    history = [r for r in _history(h14391={"opponent_fighter_id": None}) if r["id"] != 8810]
    db, conns = _wire(monkeypatch, fighters=fixed, history=history)
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 0
    assert _writes(conns) == []
    assert not [c for c in conns if not c.readonly]  # never opened a writer
    assert list(tmp_path.iterdir()) == []
    assert "ya" in capsys.readouterr().out.lower()


def _is_record_update(fid):
    return lambda norm, p: norm.startswith("UPDATE FIGHTERS SET WINS") and p["id"] == fid


@pytest.mark.parametrize(
    "fail_write",
    [
        pytest.param(_is_record_update(6632), id="third-record-update"),
        pytest.param(lambda n, p: n.startswith("UPDATE FIGHTERS SET ESPN_ID"), id="espn-update"),
        pytest.param(lambda n, p: n.startswith("DELETE"), id="delete-8810"),
        pytest.param(lambda n, p: n.startswith("UPDATE FIGHT_HISTORY_ESPN"), id="unlink-14391-last"),
    ],
)
def test_failed_guarded_write_leaves_every_row_unchanged(monkeypatch, tmp_path, capsys, fail_write):
    """Race: a row changed between the check and its write (0 rows). Codex [C1]:
    counting rollback() calls proved nothing; this checks the ROWS."""
    db, conns = _wire(monkeypatch)
    before = db.snapshot()
    db.fail_write = fail_write
    assert cr.main(["--apply", "--backup-dir", str(tmp_path)]) == 1
    assert db.snapshot() == before
    assert all(c.commits == 0 for c in conns)
    assert "NO CUADRA" in capsys.readouterr().out


def test_apply_without_owner_key_aborts_before_connecting(monkeypatch, tmp_path):
    db, conns = _wire(monkeypatch, owner=False)
    with pytest.raises(SystemExit):
        cr.main(["--apply", "--backup-dir", str(tmp_path)])
    assert not [c for c in conns if not c.readonly]
    assert db.write_calls == 0


def test_apply_without_backup_dir_aborts(monkeypatch):
    db, conns = _wire(monkeypatch)
    with pytest.raises(SystemExit):
        cr.main(["--apply"])
    assert db.write_calls == 0
