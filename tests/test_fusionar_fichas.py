"""scripts/fusionar_fichas.py: merge fighter pairs by FIXED ids, never by name.

Two layers of tests:

* fakedb (``RecordingConnection`` from conftest), always run, also in the CI:
  the guards (Friday/Saturday, dry run by default, homonym guard, identity,
  shared fight, unknown FK table, leftover references) and the ORDER and SHAPE
  of the SQL (backup first, corners + winner in one statement, FK check before
  the DELETE).

* real Postgres, skipped unless ``FUSION_TEST_DATABASE_URL`` points to a
  DISPOSABLE database. They build their own schema (the constraints copied
  from production on 1-dec-2026) inside a throwaway schema and never look at
  ``DATABASE_URL``: a merge test must never be one typo away from production.
"""

from __future__ import annotations

import os
import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from scripts import fusionar_fichas as ff

# --------------------------------------------------------------------------
# fakedb helpers
# --------------------------------------------------------------------------

THURSDAY_NOON_UTC = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)

PROD_FK_COLUMNS = [
    ("fight_bonuses", "fighter_id"),
    ("fight_history_espn", "fighter_id"),
    ("fight_history_espn", "opponent_fighter_id"),
    ("fight_stats", "fighter_id"),
    ("fight_stats_rounds", "fighter_id"),
    ("fights", "fighter_blue_id"),
    ("fights", "fighter_red_id"),
    ("fights", "winner_id"),
    ("hall_of_fame", "fighter_a_id"),
    ("hall_of_fame", "fighter_b_id"),
    ("hall_of_fame", "fighter_id"),
    ("news", "fighter_id"),
    ("rankings", "fighter_id"),
    ("weigh_ins", "fighter_id"),
]

BRUNO = ff.Merge(
    task="u-i6b",
    duplicate=ff.Identity(9152, ("Bruno Silva",), date(1990, 3, 16)),
    keeper=ff.Identity(1807, ("Bruno Silva",), date(1990, 3, 16)),
    impose={"nickname": "Bulldog"},
)


def _tag(sql) -> str | None:
    match = re.search(r"--\s*fusion:([a-z_]+)", str(sql))
    return match.group(1) if match else None


def make_responder(
    *,
    identities=None,
    shared_fights=(),
    live_events=(),
    fk_columns=None,
    leftover=0,
    deleted_fighters=1,
    espn_owners=(),
    row=None,
):
    """Postgres stand-in keyed on the ``-- fusion:<tag>`` comment each query of
    the script carries. Every count answers 0 unless told otherwise."""
    identities = identities if identities is not None else {
        9152: ("Bruno Silva", date(1990, 3, 16)),
        1807: ("Bruno Silva", date(1990, 3, 16)),
    }
    fk_columns = fk_columns if fk_columns is not None else PROD_FK_COLUMNS
    state = {"deleted": False}

    def responder(sql, params):
        tag = _tag(sql)
        if str(sql).lstrip().upper().startswith("EXPLAIN"):
            return []
        if tag == "total" and re.search(r"FROM fighters\b", str(sql)):
            return [(100 - (1 if state["deleted"] else 0),)]
        if tag == "delete_fighter":
            state["deleted"] = True
        if tag == "identity":
            wanted = params[0] if isinstance(params, (list, tuple)) else params["ids"]
            return [(i, n, b) for i, (n, b) in identities.items() if i in wanted]
        if tag == "shared_fights":
            return [(f,) for f in shared_fights]
        if tag == "live_events":
            return list(live_events)
        if tag == "fk_columns":
            return list(fk_columns)
        if tag == "leftover":
            return [(leftover,)]
        if tag == "delete_fighter":
            return [(1,)] * deleted_fighters
        if tag == "fighter_row":
            values = row or {}
            return [tuple(values.get(c) for c in ff.FIGHTER_COLUMNS)]
        if tag == "espn_owner":
            return [(o,) for o in espn_owners]
        if tag == "set_espn_id":
            return [(params["id"],)]
        if tag in ("count", "total", "conflicts"):
            return [(0,)]
        return []

    return responder


def statements(conn) -> list[str]:
    return [str(sql) for cur in conn.cursors for sql, _ in cur.executed]


WRITE_RE = re.compile(r"^\s*(?:--[^\n]*\n\s*)*(INSERT|UPDATE|DELETE|CREATE|ALTER|DROP)\b", re.I)


def writes(conn) -> list[str]:
    return [s for s in statements(conn) if WRITE_RE.match(s)]


class Connector:
    """``connect`` double: remembers how it was called and hands out one
    RecordingConnection."""

    def __init__(self, fakedb, responder):
        self.conn = fakedb.Connection(responder)
        self.calls: list[bool] = []

    def __call__(self, readonly: bool):
        self.calls.append(readonly)
        return self.conn


@pytest.fixture
def one_pair(monkeypatch):
    """main() runs the real batch names; here u-i6b holds only BRUNO, so the
    fake database does not need to know every record of the real list."""
    monkeypatch.setattr(ff, "BATCHES", {"u-i6b": [BRUNO], "u-i6c": [], "u-i6d": []})


# --------------------------------------------------------------------------
# guards that need no database
# --------------------------------------------------------------------------


def test_por_defecto_es_ensayo(fakedb, one_pair):
    assert ff.parse_args(["--lote", "u-i6b"]).aplicar is False

    connector = Connector(fakedb, make_responder())
    code = ff.main(["--lote", "u-i6b"], now=THURSDAY_NOON_UTC, connect=connector)

    assert code == 0
    assert connector.calls == [True], "the dry run must open a READ ONLY session"
    assert connector.conn.commits == 0
    assert writes(connector.conn) == [], "a dry run executes no write, only SELECT/EXPLAIN"


@pytest.mark.parametrize(
    "now, day",
    [
        (datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc), "viernes"),
        (datetime(2026, 12, 5, 21, 0, tzinfo=timezone.utc), "sábado"),
        # Thursday 23:30 UTC is already Friday 00:30 in Madrid.
        (datetime(2026, 12, 3, 23, 30, tzinfo=timezone.utc), "viernes"),
        # Saturday 23:30 UTC is Sunday 00:30 in Madrid: allowed by the day rule.
        (datetime(2026, 12, 5, 23, 30, tzinfo=timezone.utc), None),
        (THURSDAY_NOON_UTC, None),
    ],
)
def test_dia_bloqueado_se_mide_en_madrid(now, day):
    assert ff.blocked_day(now) == day


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 5, 21, 0, tzinfo=timezone.utc),
    ],
)
def test_rechaza_viernes_y_sabado(now, fakedb, one_pair):
    connector = Connector(fakedb, make_responder())
    code = ff.main(["--lote", "u-i6b", "--aplicar"], now=now, connect=connector)
    assert code == 1
    assert connector.calls == [], "on Friday/Saturday it must not even connect"


def test_lote_desconocido_no_conecta(fakedb, one_pair):
    connector = Connector(fakedb, make_responder())
    with pytest.raises(SystemExit):
        ff.main(["--lote", "u-i6z"], now=THURSDAY_NOON_UTC, connect=connector)
    assert connector.calls == []


def test_guarda_de_homonimos_rechaza_nacimientos_distintos():
    homonyms = ff.Merge(
        task="t",
        duplicate=ff.Identity(7007, ("Bruno Silva",), date(1989, 7, 13)),
        keeper=ff.Identity(1807, ("Bruno Silva",), date(1990, 3, 16)),
    )
    errors = ff.validate_operations([homonyms])
    assert errors and any("nacimiento" in e for e in errors)


def test_guarda_de_homonimos_rechaza_fichas_vetadas():
    # Even with matching birth dates, 7007 (Bruno «Blindado») never merges.
    vetoed = ff.Merge(
        task="t",
        duplicate=ff.Identity(7007, ("Bruno Silva",), date(1989, 7, 13)),
        keeper=ff.Identity(4242, ("Bruno Silva",), date(1989, 7, 13)),
    )
    errors = ff.validate_operations([vetoed])
    assert errors and any("7007" in e for e in errors)


def test_los_lotes_reales_son_validos():
    every = [op for ops in ff.BATCHES.values() for op in ops]
    assert ff.validate_operations(every) == []
    merged_ids = {
        i for op in every if isinstance(op, ff.Merge)
        for i in (op.duplicate.fighter_id, op.keeper.fighter_id)
    }
    assert not merged_ids & ff.NEVER_MERGE
    assert set(ff.BATCHES) == {"u-i6b", "u-i6c", "u-i6d"}


def _field_fix(fighter_id: int) -> ff.FieldFix:
    return next(
        op for ops in ff.BATCHES.values() for op in ops
        if isinstance(op, ff.FieldFix) and op.fighter.fighter_id == fighter_id
    )


def test_7007_lleva_la_foto_el_alcance_y_el_gimnasio_de_blindado():
    # ufc.com /athlete/bruno-silva-blindado, read on 1-dec-2026: hero photo of
    # his 30-mar-2024 fight (fight 4057, the 7007's), leg reach 42.00 in.
    fields = _field_fix(7007).set_fields
    assert fields["full_body_url"] == (
        "https://www.ufc.com/images/styles/athlete_bio_full_body/s3/2024-10/4/"
        "SILVA_BRUNO_L_3-30.png?itok=6v11Ste_"
    )
    assert fields["leg_reach_cm"] == Decimal("106.7")
    assert fields["trains_at"] == "Evolucao Thai - Curitiba"


def test_un_homonimo_que_conserva_el_nombre_no_queda_a_null_para_enrich_fullbody():
    # enrich_fullbody (daily cron) picks every fighter with one of these three
    # NULL, guesses the ufc.com slug from the NAME and does not skip repeated
    # names: a NULL here on a homonym that keeps its name is refilled the next
    # morning with the other person's page (that is how the 7007 got dirty).
    enrich_fullbody_columns = ("full_body_url", "leg_reach_cm", "trains_at")
    for ops in ff.BATCHES.values():
        for op in ops:
            if not isinstance(op, ff.FieldFix) or op.fighter.fighter_id not in ff.NEVER_MERGE:
                continue
            if "name" in op.set_fields:
                continue  # a new name means a different slug
            nulled = [c for c in enrich_fullbody_columns
                      if c in op.set_fields and op.set_fields[c] is None]
            assert nulled == [], f"{op.fighter.fighter_id} deja a NULL {nulled}"


def test_7007_recibe_el_espn_id_de_blindado():
    # Without it, link_upcoming (which looks fighters up by espn_id) would
    # create a new espn/4333158 record the next time Blindado is booked, the
    # same road that created the 9152; and the ESPN history cron skips him.
    assert _field_fix(7007).espn_id == "4333158"


def test_espn_id_de_una_correccion_son_solo_digitos():
    bad = ff.FieldFix(task="t", fighter=ff.Identity(1, ("X",), date(2000, 1, 1)),
                      set_fields={}, espn_id="4333158 OR 1=1")
    assert any("espn_id" in e for e in ff.validate_operations([bad]))


BLINDADO_FIX = ff.FieldFix(
    task="u-i6b",
    fighter=ff.Identity(7007, ("Bruno Silva",), date(1989, 7, 13)),
    set_fields={"nickname": "Blindado"},
    espn_id="4333158",
)
BLINDADO_ID = {7007: ("Bruno Silva", date(1989, 7, 13))}


def test_correccion_pone_el_espn_id_y_anula_el_sello_del_historial(fakedb):
    conn, result, error = _apply(fakedb, make_responder(identities=BLINDADO_ID), BLINDADO_FIX)
    assert error is None
    ws = writes(conn)
    espn = [i for i, s in enumerate(ws) if _tag(s) == "set_espn_id"]
    assert len(espn) == 1
    sql = ws[espn[0]]
    assert re.search(r"espn_id\s*=", sql) and re.search(r"espn_history_checked_at\s*=\s*NULL", sql)
    backups = [i for i, s in enumerate(ws) if "fusion_bak_" in s]
    assert backups and max(backups) < espn[0], "the backup goes before any write"
    params = next(p for cur in conn.cursors for s, p in cur.executed if _tag(s) == "set_espn_id")
    assert params["espn"] == "4333158" and params["id"] == 7007


def test_correccion_aborta_si_otra_ficha_tiene_ese_espn_id(fakedb):
    responder = make_responder(identities=BLINDADO_ID, espn_owners=(9999,))
    conn, _, error = _apply(fakedb, responder, BLINDADO_FIX)
    assert isinstance(error, ff.Abort) and "9999" in str(error)
    assert writes(conn) == []


def test_correccion_aborta_si_la_ficha_ya_tiene_otro_espn_id(fakedb):
    responder = make_responder(identities=BLINDADO_ID, row={"espn_id": "1234567"})
    conn, _, error = _apply(fakedb, responder, BLINDADO_FIX)
    assert isinstance(error, ff.Abort) and "1234567" in str(error)
    assert writes(conn) == []


def test_ensayo_de_correccion_valida_el_espn_id(fakedb):
    conn = fakedb.Connection(make_responder(identities=BLINDADO_ID, espn_owners=(9999,)))
    with conn.cursor() as cur:
        plan = ff.plan_operation(cur, BLINDADO_FIX)
    assert plan["cambios"]["espn_id"] == [None, "4333158"]
    assert plan["sql_total"] == 2
    assert any("9999" in p for p in plan["problemas"])
    assert writes(conn) == []


def test_campos_impuestos_solo_de_la_lista_blanca(fakedb):
    bad = ff.FieldFix(task="t", fighter=ff.Identity(1, ("X",), date(2000, 1, 1)),
                      set_fields={"id": 2})
    assert ff.validate_operations([bad])


# --------------------------------------------------------------------------
# SQL flow against fakedb
# --------------------------------------------------------------------------


def _apply(fakedb, responder, op=BRUNO):
    conn = fakedb.Connection(responder)
    with conn.cursor() as cur:
        result = None
        error = None
        try:
            result = ff.apply_operation(cur, op, lote="u-i6b", bak_day="20261203")
        except ff.Abort as exc:
            error = exc
    return conn, result, error


def test_aplicar_empieza_por_lock_timeout(fakedb):
    conn, _, error = _apply(fakedb, make_responder())
    assert error is None
    first = statements(conn)[0]
    assert "lock_timeout" in first and "5s" in first


def test_aborta_si_la_identidad_no_cuadra(fakedb):
    responder = make_responder(identities={
        9152: ("Bruno Silva", date(1990, 3, 16)),
        1807: ("Bruno Silva", date(1989, 7, 13)),  # that is Blindado's birth date
    })
    conn, _, error = _apply(fakedb, responder)
    assert isinstance(error, ff.Abort)
    assert writes(conn) == []


def test_aborta_si_falta_una_ficha(fakedb):
    responder = make_responder(identities={1807: ("Bruno Silva", date(1990, 3, 16))})
    conn, _, error = _apply(fakedb, responder)
    assert isinstance(error, ff.Abort) and "9152" in str(error)
    assert writes(conn) == []


def test_aborta_si_comparten_pelea(fakedb):
    conn, _, error = _apply(fakedb, make_responder(shared_fights=(21251,)))
    assert isinstance(error, ff.Abort) and "21251" in str(error)
    assert writes(conn) == []


def test_tabla_nueva_con_fk_aborta_antes_de_escribir(fakedb):
    fk = PROD_FK_COLUMNS + [("fight_predictions", "fighter_id")]
    conn, _, error = _apply(fakedb, make_responder(fk_columns=fk))
    assert isinstance(error, ff.Abort) and "fight_predictions" in str(error)
    assert writes(conn) == []


def test_copia_antes_de_cualquier_escritura(fakedb):
    conn, _, error = _apply(fakedb, make_responder())
    assert error is None
    ws = writes(conn)
    first_business = next(
        i for i, s in enumerate(ws) if not re.search(r"fusion_bak_", s)
    )
    backups = ws[:first_business]
    assert backups, "the backup must come first"
    assert all("fusion_bak_20261203_" in s for s in backups)
    backed = {m.group(1) for s in backups for m in [re.search(r"fusion_bak_20261203_(\w+)", s)]}
    assert {"fighters", "fights", "fight_stats", "fight_stats_rounds", "weigh_ins",
            "fight_bonuses", "rankings", "news", "hall_of_fame",
            "fight_history_espn"} <= backed


def test_esquinas_y_ganador_en_una_sola_sentencia(fakedb):
    conn, _, _ = _apply(fakedb, make_responder())
    fights_updates = [s for s in writes(conn) if re.search(r"UPDATE\s+fights\b", s, re.I)]
    assert len(fights_updates) == 1
    only = fights_updates[0]
    for column in ("fighter_red_id", "fighter_blue_id", "winner_id"):
        assert column in only


def test_comprobacion_fk_antes_de_borrar(fakedb):
    conn, _, error = _apply(fakedb, make_responder(leftover=1))
    assert isinstance(error, ff.Abort)
    assert not any(re.search(r"DELETE\s+FROM\s+fighters\b", s, re.I) for s in writes(conn))


def test_borra_el_duplicado_al_final(fakedb):
    conn, _, error = _apply(fakedb, make_responder())
    assert error is None
    ws = writes(conn)
    deletes = [i for i, s in enumerate(ws) if re.search(r"DELETE\s+FROM\s+fighters\b", s, re.I)]
    assert deletes == [len(ws) - 1]


def test_aplicar_hace_commit_y_ensayo_no(fakedb, one_pair):
    connector = Connector(fakedb, make_responder())
    code = ff.main(["--lote", "u-i6b", "--aplicar"], now=THURSDAY_NOON_UTC, connect=connector)
    assert code == 0
    assert connector.calls == [False]
    assert connector.conn.commits == 1


def test_aplicar_con_evento_en_directo_aborta(fakedb, one_pair):
    connector = Connector(fakedb, make_responder(live_events=[(1105, "UFC Fight Night", date(2026, 12, 3))]))
    code = ff.main(["--lote", "u-i6b", "--aplicar"], now=THURSDAY_NOON_UTC, connect=connector)
    assert code == 1
    assert connector.conn.commits == 0
    assert writes(connector.conn) == []


# --------------------------------------------------------------------------
# SEMANTICS of the write SQL, executed for real on an in-memory SQLite
# --------------------------------------------------------------------------
# The fakedb tests above only see the shape of the SQL: a CASE that swapped
# the corners would still pass them. Until the Postgres tests run on a
# disposable database, these run the very statements of merge_statements and
# field_statements (only %(x)s -> :x translated) on SQLite, which keeps the
# CHECK that matters (fights_winner_is_participant) and evaluates CASE, EXISTS
# and IS NOT DISTINCT FROM like Postgres. They do not replace the Postgres
# layer (no FK catalog, no transfer_espn_assets, no backup tables).

S_DUP, S_KEEP, S_RIVAL = 9152, 1807, 6543

SQLITE_DDL = f"""
CREATE TABLE fighters (id INTEGER PRIMARY KEY, {', '.join(c for c in ff.FIGHTER_COLUMNS)}, updated_at);
CREATE TABLE fights (
    id INTEGER PRIMARY KEY, fighter_red_id INTEGER, fighter_blue_id INTEGER, winner_id INTEGER,
    updated_at,
    CHECK (fighter_red_id <> fighter_blue_id),
    CHECK (winner_id IS NULL OR winner_id = fighter_red_id OR winner_id = fighter_blue_id)
);
CREATE TABLE fight_stats (id INTEGER PRIMARY KEY, fight_id, fighter_id, sig, UNIQUE (fight_id, fighter_id));
CREATE TABLE fight_stats_rounds (id INTEGER PRIMARY KEY, fight_id, fighter_id, round, UNIQUE (fight_id, fighter_id, round));
CREATE TABLE weigh_ins (id INTEGER PRIMARY KEY, fight_id, fighter_id, UNIQUE (fight_id, fighter_id));
CREATE TABLE fight_bonuses (id INTEGER PRIMARY KEY, event_id, fight_id, fighter_id, bonus_type);
CREATE UNIQUE INDEX potn ON fight_bonuses (event_id, bonus_type, fighter_id) WHERE fighter_id IS NOT NULL;
CREATE TABLE rankings (id INTEGER PRIMARY KEY, fighter_id, promotion_id, division, rank_position, snapshot_date,
    UNIQUE (fighter_id, promotion_id, division, snapshot_date));
CREATE TABLE news (id INTEGER PRIMARY KEY, fighter_id);
CREATE TABLE hall_of_fame (id INTEGER PRIMARY KEY, fighter_id, fighter_a_id, fighter_b_id);
"""


@pytest.fixture
def lite():
    import sqlite3

    sqlite3.register_adapter(Decimal, str)
    sqlite3.register_adapter(date, date.isoformat)
    db = sqlite3.connect(":memory:")
    db.create_function("now", 0, lambda: "now")
    db.executescript(SQLITE_DDL)
    db.executemany(
        "INSERT INTO fighters (id, name, nickname, instagram_url) VALUES (?, ?, ?, ?)",
        [(S_KEEP, "Bruno Silva", "Blindado", None),
         (S_DUP, "Bruno Silva", None, "https://www.instagram.com/dup/"),
         (S_RIVAL, "Jafel Filho", None, None)],
    )
    yield db
    db.close()


def _run_lite(db, statements):
    for sql, params in statements:
        sql = re.sub(r"%\((\w+)\)s", r":\1", sql)
        # SQLite wants AS before a DELETE/UPDATE alias; Postgres takes both.
        sql = re.sub(r"\b(DELETE FROM|UPDATE|FROM) (\w+) (t|k|d)\b", r"\1 \2 AS \3", sql)
        db.execute(sql, params)


def _lite_merge(impose=None):
    return ff.Merge(
        task="t",
        duplicate=ff.Identity(S_DUP, ("Bruno Silva",), date(1990, 3, 16)),
        keeper=ff.Identity(S_KEEP, ("Bruno Silva",), date(1990, 3, 16)),
        impose=impose or {},
    )


def test_sql_esquinas_y_ganador_van_al_keeper_y_el_rival_no_se_mueve(lite):
    lite.executemany(
        "INSERT INTO fights (id, fighter_red_id, fighter_blue_id, winner_id) VALUES (?, ?, ?, ?)",
        [(1, S_RIVAL, S_DUP, S_DUP),      # dup in blue, won
         (2, S_DUP, S_RIVAL, S_RIVAL),    # dup in red, lost
         (3, S_DUP, S_RIVAL, None),       # no winner yet (the 21251)
         (4, S_KEEP, S_RIVAL, S_KEEP)],   # keeper's own fight
    )
    _run_lite(lite, ff.merge_statements(_lite_merge()))
    rows = lite.execute("SELECT id, fighter_red_id, fighter_blue_id, winner_id FROM fights ORDER BY id").fetchall()
    assert rows == [
        (1, S_RIVAL, S_KEEP, S_KEEP),
        (2, S_KEEP, S_RIVAL, S_RIVAL),
        (3, S_KEEP, S_RIVAL, None),
        (4, S_KEEP, S_RIVAL, S_KEEP),
    ]


def test_sql_choques_gana_el_keeper_y_lo_demas_se_mueve(lite):
    lite.executemany("INSERT INTO fight_stats (fight_id, fighter_id, sig) VALUES (?, ?, ?)",
                     [(5, S_KEEP, 10), (5, S_DUP, 99), (6, S_DUP, 7)])
    lite.executemany("INSERT INTO fight_stats_rounds (fight_id, fighter_id, round) VALUES (?, ?, ?)",
                     [(6, S_DUP, r) for r in (1, 2, 3)] + [(5, S_KEEP, 1), (5, S_DUP, 1)])
    lite.executemany("INSERT INTO weigh_ins (fight_id, fighter_id) VALUES (?, ?)", [(6, S_DUP), (6, S_RIVAL)])
    lite.executemany("INSERT INTO fight_bonuses (event_id, fight_id, fighter_id, bonus_type) VALUES (?, ?, ?, ?)",
                     [(9, 6, S_DUP, "POTN"), (8, 4, S_KEEP, "POTN"), (8, 5, S_DUP, "POTN")])
    lite.executemany(
        "INSERT INTO rankings (fighter_id, promotion_id, division, rank_position, snapshot_date) VALUES (?, 1, 'flyweight', ?, ?)",
        [(S_KEEP, 7, "2026-11-01"), (S_DUP, 8, "2026-11-01"), (S_DUP, 9, "2026-11-08")],
    )
    lite.execute("INSERT INTO news (fighter_id) VALUES (?)", (S_DUP,))
    lite.execute("INSERT INTO hall_of_fame (fighter_a_id, fighter_b_id) VALUES (?, ?)", (S_DUP, S_RIVAL))
    _run_lite(lite, ff.merge_statements(_lite_merge()))

    def rows(sql):
        return lite.execute(sql).fetchall()

    assert rows("SELECT fight_id, fighter_id, sig FROM fight_stats ORDER BY fight_id") == [(5, S_KEEP, 10), (6, S_KEEP, 7)]
    assert rows("SELECT count(*) FROM fight_stats_rounds WHERE fighter_id = 1807") == [(4,)]
    assert rows("SELECT fighter_id FROM weigh_ins ORDER BY fighter_id") == [(S_KEEP,), (S_RIVAL,)]
    assert rows("SELECT event_id, fighter_id FROM fight_bonuses ORDER BY event_id") == [(8, S_KEEP), (9, S_KEEP)]
    assert rows("SELECT rank_position, snapshot_date FROM rankings ORDER BY snapshot_date") == [
        (7, "2026-11-01"), (9, "2026-11-08")]
    assert rows("SELECT fighter_id FROM news") == [(S_KEEP,)]
    assert rows("SELECT fighter_a_id, fighter_b_id FROM hall_of_fame") == [(S_KEEP, S_RIVAL)]
    for table in ("fights", "fight_stats", "fight_stats_rounds", "weigh_ins", "fight_bonuses", "rankings", "news"):
        assert rows(f"SELECT count(*) FROM {table} WHERE fighter_id = {S_DUP}" if table != "fights"
                    else f"SELECT count(*) FROM fights WHERE {S_DUP} IN (fighter_red_id, fighter_blue_id, winner_id)") == [(0,)]


def test_sql_rellena_los_null_del_keeper_y_lo_impuesto_gana(lite):
    lite.execute("UPDATE fighters SET trains_at = 'Fight Ready' WHERE id = ?", (S_KEEP,))
    lite.execute("UPDATE fighters SET trains_at = 'Other Gym' WHERE id = ?", (S_DUP,))
    _run_lite(lite, ff.field_statements(_lite_merge({"nickname": "Bulldog", "wins": 15})))
    row = lite.execute("SELECT nickname, wins, instagram_url, trains_at FROM fighters WHERE id = ?",
                       (S_KEEP,)).fetchone()
    # imposed > keeper's own value > duplicate's value (only into a NULL)
    assert row == ("Bulldog", 15, "https://www.instagram.com/dup/", "Fight Ready")


# --------------------------------------------------------------------------
# real Postgres (disposable database only)
# --------------------------------------------------------------------------

TEST_URL = os.environ.get("FUSION_TEST_DATABASE_URL", "").strip()
pg = pytest.mark.skipif(
    not TEST_URL or TEST_URL == os.environ.get("DATABASE_URL", "").strip(),
    reason="needs FUSION_TEST_DATABASE_URL pointing to a DISPOSABLE Postgres",
)

SCHEMA_DDL = """
CREATE TABLE fighters (
    id SERIAL PRIMARY KEY, name TEXT NOT NULL, nickname TEXT, nationality TEXT,
    birth_date DATE, height_cm NUMERIC, reach_cm NUMERIC, stance TEXT,
    weight_grams INTEGER, wins INTEGER DEFAULT 0, losses INTEGER DEFAULT 0,
    draws INTEGER DEFAULT 0, source TEXT, source_id TEXT,
    updated_at TIMESTAMPTZ DEFAULT now(), headshot_url TEXT, full_body_url TEXT,
    leg_reach_cm NUMERIC, trains_at TEXT, standing_body_url TEXT, birth_place TEXT,
    octagon_debut DATE, fighter_facts JSONB, fighter_qa JSONB, espn_id TEXT,
    espn_history_checked_at TIMESTAMPTZ, standing_body_url_l TEXT,
    standing_body_url_r TEXT, wins_by_ko INTEGER, wins_by_submission INTEGER,
    first_round_finishes INTEGER, instagram_url TEXT, x_url TEXT,
    UNIQUE (source, source_id)
);
CREATE UNIQUE INDEX fighters_espn_id_key ON fighters (espn_id) WHERE espn_id IS NOT NULL;
CREATE TABLE events (id SERIAL PRIMARY KEY, name TEXT, event_date DATE, status TEXT);
CREATE TABLE fights (
    id SERIAL PRIMARY KEY, event_id INTEGER,
    fighter_red_id INTEGER REFERENCES fighters(id),
    fighter_blue_id INTEGER REFERENCES fighters(id),
    winner_id INTEGER REFERENCES fighters(id),
    fighter_red_name TEXT, fighter_blue_name TEXT, source TEXT, source_id TEXT,
    status TEXT, updated_at TIMESTAMPTZ DEFAULT now(),
    UNIQUE (source, source_id),
    CONSTRAINT fights_red_ne_blue CHECK (fighter_red_id <> fighter_blue_id),
    CONSTRAINT fights_winner_is_participant CHECK (
        winner_id IS NULL OR winner_id = fighter_red_id OR winner_id = fighter_blue_id)
);
CREATE TABLE fight_stats (
    id SERIAL PRIMARY KEY, fight_id INTEGER, fighter_id INTEGER REFERENCES fighters(id),
    sig_strikes_landed INTEGER, UNIQUE (fight_id, fighter_id)
);
CREATE TABLE fight_stats_rounds (
    id SERIAL PRIMARY KEY, fight_id INTEGER NOT NULL,
    fighter_id INTEGER NOT NULL REFERENCES fighters(id) ON DELETE CASCADE,
    round INTEGER NOT NULL, sig_strikes_landed INTEGER,
    UNIQUE (fight_id, fighter_id, round)
);
CREATE TABLE weigh_ins (
    id SERIAL PRIMARY KEY, fight_id INTEGER NOT NULL,
    fighter_id INTEGER NOT NULL REFERENCES fighters(id) ON DELETE CASCADE,
    weight_lbs NUMERIC, missed_weight BOOLEAN NOT NULL DEFAULT false,
    UNIQUE (fight_id, fighter_id)
);
CREATE TABLE fight_bonuses (
    id SERIAL PRIMARY KEY, event_id INTEGER NOT NULL, fight_id INTEGER,
    fighter_id INTEGER REFERENCES fighters(id) ON DELETE CASCADE,
    bonus_type TEXT NOT NULL CHECK (bonus_type IN ('FOTN', 'POTN')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (event_id, bonus_type, fight_id, fighter_id)
);
CREATE UNIQUE INDEX idx_fight_bonuses_potn ON fight_bonuses (event_id, bonus_type, fighter_id)
    WHERE fighter_id IS NOT NULL;
CREATE TABLE rankings (
    id SERIAL PRIMARY KEY, fighter_id INTEGER REFERENCES fighters(id),
    promotion_id INTEGER, division TEXT NOT NULL, rank_position INTEGER NOT NULL,
    snapshot_date DATE NOT NULL, is_champion BOOLEAN NOT NULL DEFAULT false,
    fighter_name TEXT,
    UNIQUE (promotion_id, division, rank_position, snapshot_date),
    UNIQUE (fighter_id, promotion_id, division, snapshot_date)
);
CREATE TABLE news (
    id SERIAL PRIMARY KEY, headline TEXT NOT NULL, url TEXT UNIQUE,
    fighter_id INTEGER REFERENCES fighters(id)
);
CREATE TABLE hall_of_fame (
    id SERIAL PRIMARY KEY, wing TEXT NOT NULL, display_name TEXT NOT NULL,
    fighter_id INTEGER REFERENCES fighters(id),
    fighter_a_id INTEGER REFERENCES fighters(id),
    fighter_b_id INTEGER REFERENCES fighters(id),
    UNIQUE (wing, display_name)
);
CREATE TABLE fight_history_espn (
    id SERIAL PRIMARY KEY,
    fighter_id INTEGER NOT NULL REFERENCES fighters(id) ON DELETE CASCADE,
    espn_competition_id TEXT NOT NULL,
    opponent_fighter_id INTEGER REFERENCES fighters(id) ON DELETE SET NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (fighter_id, espn_competition_id)
);
"""

DUP, KEEP, RIVAL, OTHER = 9152, 1807, 6543, 7007


@pytest.fixture
def pgcur():
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(TEST_URL)
    schema = f"fusion_test_{uuid.uuid4().hex[:8]}"
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema}")
            cur.execute(f"SET search_path TO {schema}, public")
            cur.execute(SCHEMA_DDL)
            for fid, name, born, extra in (
                (KEEP, "Bruno Silva", date(1990, 3, 16), {"nickname": "Blindado", "source": "ufcstats", "source_id": "k"}),
                (DUP, "Bruno Silva", date(1990, 3, 16), {"source": "espn", "source_id": "3895544", "espn_id": "3895544"}),
                (RIVAL, "Jafel Filho", date(1993, 1, 1), {"source": "ufcstats", "source_id": "r"}),
                (OTHER, "Bruno Silva", date(1989, 7, 13), {"source": "ufcstats", "source_id": "o"}),
            ):
                cols = ["id", "name", "birth_date", *extra]
                cur.execute(
                    f"INSERT INTO fighters ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                    (fid, name, born, *extra.values()),
                )
            yield cur
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        conn.commit()
        conn.close()


def _merge(impose=None):
    return ff.Merge(
        task="t",
        duplicate=ff.Identity(DUP, ("Bruno Silva",), date(1990, 3, 16)),
        keeper=ff.Identity(KEEP, ("Bruno Silva",), date(1990, 3, 16)),
        impose=impose or {},
    )


def _one(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchone()[0]


@pg
def test_pg_esquina_y_ganador_en_una_sentencia(pgcur):
    pgcur.execute(
        "INSERT INTO fights (id, fighter_red_id, fighter_blue_id, winner_id) VALUES (1, %s, %s, %s)",
        (RIVAL, DUP, DUP),
    )
    ff.apply_operation(pgcur, _merge(), lote="t", bak_day="20990101")
    pgcur.execute("SELECT fighter_red_id, fighter_blue_id, winner_id FROM fights WHERE id = 1")
    assert pgcur.fetchone() == (RIVAL, KEEP, KEEP)


@pg
def test_pg_conserva_asaltos_pesaje_y_bonos_del_dup(pgcur):
    pgcur.execute("INSERT INTO fights (id, fighter_red_id, fighter_blue_id) VALUES (1, %s, %s)", (DUP, RIVAL))
    for rnd in range(1, 4):
        for fighter in (DUP,):
            pgcur.execute(
                "INSERT INTO fight_stats_rounds (fight_id, fighter_id, round) VALUES (1, %s, %s)",
                (fighter, rnd),
            )
    pgcur.execute("INSERT INTO fight_stats_rounds (fight_id, fighter_id, round) VALUES (2, %s, 1), (2, %s, 2), (2, %s, 3)", (DUP, DUP, DUP))
    pgcur.execute("INSERT INTO weigh_ins (fight_id, fighter_id, weight_lbs) VALUES (1, %s, 125.5)", (DUP,))
    pgcur.execute("INSERT INTO fight_bonuses (event_id, fight_id, fighter_id, bonus_type) VALUES (9, 1, %s, 'POTN')", (DUP,))
    ff.apply_operation(pgcur, _merge(), lote="t", bak_day="20990101")
    assert _one(pgcur, "SELECT count(*) FROM fight_stats_rounds WHERE fighter_id = %s", (KEEP,)) == 6
    assert _one(pgcur, "SELECT count(*) FROM weigh_ins WHERE fighter_id = %s", (KEEP,)) == 1
    assert _one(pgcur, "SELECT count(*) FROM fight_bonuses WHERE fighter_id = %s", (KEEP,)) == 1
    assert _one(pgcur, "SELECT count(*) FROM fighters WHERE id = %s", (DUP,)) == 0


@pg
def test_pg_deduplica_conflictos_unicos(pgcur):
    pgcur.execute("INSERT INTO fight_stats (fight_id, fighter_id, sig_strikes_landed) VALUES (5, %s, 10), (5, %s, 99)", (KEEP, DUP))
    pgcur.execute(
        "INSERT INTO rankings (fighter_id, promotion_id, division, rank_position, snapshot_date) "
        "VALUES (%s, 1, 'flyweight', 7, '2026-11-01'), (%s, 1, 'flyweight', 8, '2026-11-01')",
        (KEEP, DUP),
    )
    ff.apply_operation(pgcur, _merge(), lote="t", bak_day="20990101")
    pgcur.execute("SELECT sig_strikes_landed FROM fight_stats WHERE fighter_id = %s", (KEEP,))
    assert pgcur.fetchall() == [(10,)]
    pgcur.execute("SELECT rank_position FROM rankings WHERE fighter_id = %s", (KEEP,))
    assert pgcur.fetchall() == [(7,)]


@pg
def test_pg_mueve_hall_of_fame_y_noticias(pgcur):
    pgcur.execute("INSERT INTO hall_of_fame (wing, display_name, fighter_a_id, fighter_b_id) VALUES ('fight', 'X vs Y', %s, %s)", (DUP, RIVAL))
    pgcur.execute("INSERT INTO news (headline, url, fighter_id) VALUES ('n', 'u', %s)", (DUP,))
    ff.apply_operation(pgcur, _merge(), lote="t", bak_day="20990101")
    pgcur.execute("SELECT fighter_a_id, fighter_b_id FROM hall_of_fame")
    assert pgcur.fetchone() == (KEEP, RIVAL)
    assert _one(pgcur, "SELECT fighter_id FROM news") == KEEP


@pg
def test_pg_mueve_historial_y_espn_id(pgcur):
    for n in range(15):
        pgcur.execute("INSERT INTO fight_history_espn (fighter_id, espn_competition_id) VALUES (%s, %s)", (DUP, f"c{n}"))
    pgcur.execute("INSERT INTO fight_history_espn (fighter_id, espn_competition_id, opponent_fighter_id) VALUES (%s, 'z', %s)", (RIVAL, DUP))
    ff.apply_operation(pgcur, _merge(), lote="t", bak_day="20990101")
    assert _one(pgcur, "SELECT count(*) FROM fight_history_espn WHERE fighter_id = %s", (KEEP,)) == 15
    assert _one(pgcur, "SELECT opponent_fighter_id FROM fight_history_espn WHERE fighter_id = %s", (RIVAL,)) == KEEP
    assert _one(pgcur, "SELECT espn_id FROM fighters WHERE id = %s", (KEEP,)) == "3895544"


@pg
def test_pg_los_campos_impuestos_ganan_y_el_resto_se_rellena(pgcur):
    pgcur.execute("UPDATE fighters SET instagram_url = 'https://www.instagram.com/dup/' WHERE id = %s", (DUP,))
    ff.apply_operation(pgcur, _merge({"nickname": "Bulldog", "wins": 15}), lote="t", bak_day="20990101")
    pgcur.execute("SELECT nickname, wins, instagram_url FROM fighters WHERE id = %s", (KEEP,))
    assert pgcur.fetchone() == ("Bulldog", 15, "https://www.instagram.com/dup/")


@pg
def test_pg_copia_en_tablas_fusion_bak(pgcur):
    pgcur.execute("INSERT INTO fights (id, fighter_red_id, fighter_blue_id) VALUES (1, %s, %s)", (DUP, RIVAL))
    ff.apply_operation(pgcur, _merge(), lote="t", bak_day="20990101")
    assert _one(pgcur, "SELECT count(*) FROM fusion_bak_20990101_fighters") == 2
    assert _one(pgcur, "SELECT count(*) FROM fusion_bak_20990101_fights") == 1


@pg
def test_pg_aborta_si_comparten_pelea_sin_cambiar_nada(pgcur):
    pgcur.execute("INSERT INTO fights (id, fighter_red_id, fighter_blue_id) VALUES (1, %s, %s)", (DUP, KEEP))
    with pytest.raises(ff.Abort):
        ff.apply_operation(pgcur, _merge(), lote="t", bak_day="20990101")
    pgcur.connection.rollback()


@pg
def test_pg_comprobacion_fk_dinamica(pgcur):
    pgcur.execute("CREATE TABLE fight_predictions (id SERIAL, fighter_id INTEGER REFERENCES fighters(id))")
    with pytest.raises(ff.Abort, match="fight_predictions"):
        ff.apply_operation(pgcur, _merge(), lote="t", bak_day="20990101")


@pg
def test_pg_correccion_pone_espn_id_y_sello_a_null(pgcur):
    pgcur.execute("UPDATE fighters SET espn_history_checked_at = now() WHERE id = %s", (OTHER,))
    fix = ff.FieldFix(
        task="t", fighter=ff.Identity(OTHER, ("Bruno Silva",), date(1989, 7, 13)),
        set_fields={"leg_reach_cm": Decimal("106.7")}, espn_id="4333158",
    )
    ff.apply_operation(pgcur, fix, lote="t", bak_day="20990101")
    pgcur.execute("SELECT espn_id, espn_history_checked_at, leg_reach_cm FROM fighters WHERE id = %s", (OTHER,))
    assert pgcur.fetchone() == ("4333158", None, Decimal("106.7"))
    assert _one(pgcur, "SELECT count(*) FROM fusion_bak_20990101_fighters WHERE id = %s", (OTHER,)) == 1


@pg
def test_pg_correccion_no_roba_un_espn_id_ajeno(pgcur):
    fix = ff.FieldFix(
        task="t", fighter=ff.Identity(OTHER, ("Bruno Silva",), date(1989, 7, 13)),
        set_fields={}, espn_id="3895544",  # the DUP's
    )
    with pytest.raises(ff.Abort, match=str(DUP)):
        ff.apply_operation(pgcur, fix, lote="t", bak_day="20990101")
    assert _one(pgcur, "SELECT espn_id FROM fighters WHERE id = %s", (OTHER,)) is None


@pg
def test_pg_ensayo_no_cambia_nada(pgcur):
    pgcur.execute("INSERT INTO fights (id, fighter_red_id, fighter_blue_id) VALUES (1, %s, %s)", (DUP, RIVAL))
    plan = ff.plan_operation(pgcur, _merge())
    assert plan["tablas"]["fights"]["dup"] == 1
    assert _one(pgcur, "SELECT fighter_red_id FROM fights WHERE id = 1") == DUP
    assert _one(pgcur, "SELECT count(*) FROM fighters WHERE id = %s", (DUP,)) == 1
