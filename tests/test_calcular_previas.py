# -*- coding: utf-8 -*-
"""La prevision PROVISIONAL del modelo para los combates proximos (prox-1).

QUE SE FIJA AQUI. `scripts/calcular_previas.py` recalcula cada manana, en
local con predict(), la probabilidad del modelo para los combates que aun no
se han peleado y la guarda en `fight_previews` (migracion 037). No es la
congelada: esa vive en `fight_forecasts`, manda sobre esta y este script NUNCA
la toca. Las redes que se prueban:

  1. solo entran los combates PROXIMOS: ni cancelados, ni con resultado, ni de
     un evento ya empezado (o con algun resultado), ni fuera de la ventana;
  2. un fallo de un combate se apunta y se sigue; si fallan TODOS, sale != 0;
  3. el UPSERT va por fight_id y actualiza esquinas, p, detalle y hora;
  4. se borran las filas de los que ya no son proximos, y solo esas;
  5. en seco (sin --aplicar) no se abre ninguna conexion de escritura;
  6. la migracion da SELECT a la web, lleva ON DELETE CASCADE y no da nada al
     servicio de prediccion; el workflow corre a las 06:00 UTC con el secreto.

NI RED NI POSTGRES. La conexion se falsea con el `fakedb` de conftest y el
predictor es una funcion de mentira: una bateria que abre un socket a Neon con
un .env delante escribe en PRODUCCION (ya paso).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
import yaml

from scripts import calcular_previas as cprev

RAIZ = Path(__file__).resolve().parents[1]
MIGRACION_037 = RAIZ / "db" / "migrations" / "037_fight_previews.sql"
WORKFLOW = RAIZ / ".github" / "workflows" / "refresh-previews.yml"
NOTIFY = RAIZ / ".github" / "workflows" / "notify-on-failure.yml"

# Tuesday 8-dic-2026, 06:00 UTC: the cron's moment.
AHORA = datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def fila(
    fight_id,
    event_id,
    red=None,
    blue=None,
    *,
    status=None,
    winner=None,
    method=None,
    fecha=None,
    main=None,
    prelims=None,
    early=None,
    previa=False,
):
    """One row as CANDIDATES_SQL returns it."""
    red = red if red is not None else fight_id * 10 + 1
    blue = blue if blue is not None else fight_id * 10 + 2
    return (
        fight_id,
        event_id,
        red,
        blue,
        "Rojo %s" % fight_id,
        "Azul %s" % fight_id,
        status,
        winner,
        method,
        fecha,
        main,
        prelims,
        early,
        previa,
    )


# Saturday 12-dic: prelims 22:00Z, main card 01:00Z on Sunday.
SABADO = dict(
    fecha=date(2026, 12, 12), main=utc(2026, 12, 13, 1), prelims=utc(2026, 12, 12, 22)
)
FILAS = [
    # 1110: the next event. 30002 is cancelled (and had a preview from before).
    fila(30001, 1110, 101, 102, **SABADO),
    fila(30002, 1110, 103, 104, status="cancelled", previa=True, **SABADO),
    fila(30003, 1110, 105, 106, **SABADO),
    # 1111: its prelims started an hour ago and nothing has finished yet.
    fila(
        30010,
        1111,
        fecha=date(2026, 12, 7),
        main=utc(2026, 12, 8, 8),
        prelims=utc(2026, 12, 8, 5),
        previa=True,
    ),
    # 1112: in the future by its times, but one fight already has a result.
    fila(
        30020,
        1112,
        winner=200201,
        method="KO/TKO",
        fecha=date(2026, 12, 19),
        main=utc(2026, 12, 20, 3),
    ),
    fila(30021, 1112, fecha=date(2026, 12, 19), main=utc(2026, 12, 20, 3), previa=True),
    # 1113: beyond the 21-day window. It keeps its old preview: still upcoming.
    fila(30030, 1113, fecha=date(2027, 1, 9), main=utc(2027, 1, 10, 3), previa=True),
    # 1114: only the date, no times (start = that day 00:00 UTC).
    fila(30040, 1114, fecha=date(2026, 12, 26)),
]


def plan(filas=FILAS, ahora=AHORA, dias=21):
    return cprev.plan_previews(cprev.candidates_from_rows(filas), ahora, dias)


# --- 1. Que combates son PROXIMOS -------------------------------------------
def test_solo_entran_los_proximos():
    proximos, _ = plan()
    assert [c.fight_id for c in proximos] == [30001, 30003, 30040]


def test_cancelado_fuera():
    proximos, _ = plan()
    assert 30002 not in {c.fight_id for c in proximos}


def test_con_resultado_fuera_y_su_evento_entero_tambien():
    proximos, _ = plan()
    ids = {c.fight_id for c in proximos}
    assert 30020 not in ids
    assert 30021 not in ids, "el evento ya tiene un resultado: no se toca"


def test_un_metodo_sin_ganador_tambien_es_resultado():
    # A draw or a no contest: winner NULL, method set.
    filas = [fila(1, 9, method="Decision - Draw", **SABADO), fila(2, 9, **SABADO)]
    proximos, _ = plan(filas)
    assert proximos == []


def test_evento_empezado_fuera():
    proximos, _ = plan()
    assert 30010 not in {c.fight_id for c in proximos}


def test_el_inicio_es_la_primera_hora_conocida():
    # Early prelims at 20:00Z: at 21:00Z the event has started even though the
    # main card is hours away.
    filas = [
        fila(
            1,
            9,
            fecha=date(2026, 12, 12),
            main=utc(2026, 12, 13, 1),
            prelims=utc(2026, 12, 12, 22),
            early=utc(2026, 12, 12, 20),
        )
    ]
    assert plan(filas, ahora=utc(2026, 12, 12, 19, 59))[0] != []
    assert plan(filas, ahora=utc(2026, 12, 12, 21))[0] == []


def test_fuera_de_ventana_fuera():
    proximos, _ = plan()
    assert 30030 not in {c.fight_id for c in proximos}
    proximos, _ = plan(dias=40)
    assert 30030 in {c.fight_id for c in proximos}


def test_solo_fecha_sin_horas_cuenta_desde_las_00_utc():
    filas = [fila(1, 9, fecha=date(2026, 12, 12))]
    assert plan(filas, ahora=utc(2026, 12, 11, 23, 59))[0] != []
    # The Saturday cron (06:00Z) does not touch an event with no times.
    assert plan(filas, ahora=utc(2026, 12, 12, 6))[0] == []


def test_sin_esquinas_no_se_calcula():
    filas = [fila(1, 9, **SABADO)]
    filas[0] = filas[0][:2] + (None,) + filas[0][3:]
    assert plan(filas)[0] == []


def test_hora_sin_zona_se_lee_como_utc():
    filas = [fila(1, 9, fecha=date(2026, 12, 12), main=datetime(2026, 12, 13, 1))]
    assert [c.fight_id for c in plan(filas)[0]] == [1]


# --- 4. Que filas se BORRAN ----------------------------------------------------
def test_se_borran_solo_los_que_ya_no_son_proximos():
    _, borrar = plan()
    # Cancelled, event started, event with a result. NOT 30030 (out of the
    # window but still upcoming) and nothing without a preview.
    assert borrar == [30002, 30010, 30021]


def test_sin_previa_no_hay_nada_que_borrar():
    filas = [fila(1, 9, status="cancelled", **SABADO)]
    assert plan(filas)[1] == []


# --- 2. Calcular: un fallo no para a los demas --------------------------------
def predictor_falso(fallan=()):
    llamadas = []

    def predictor(red, blue, fight_id):
        llamadas.append((red, blue, fight_id))
        if fight_id in fallan:
            raise RuntimeError("sin datos del %s" % fight_id)
        return {
            "redProbability": 0.6 if fight_id % 2 else 0.4,
            "fighters": {"red": {"id": red}, "blue": {"id": blue}},
            "topFeatures": [{"name": "reach_diff", "value": 1.5}],
            "methodPrediction": {"ko": 0.3, "sub": 0.1, "dec": 0.6},
            "lowConfidence": False,
            "context": {"anchorFightId": fight_id},
            "otraCosa": "no viaja",
        }

    predictor.llamadas = llamadas
    return predictor


def test_calcula_con_las_esquinas_de_hoy_y_anclado_al_combate():
    proximos, _ = plan()
    pred = predictor_falso()
    previas, fallos = cprev.compute_previews(proximos, pred, "2026-11-30T00:00:00Z")
    assert fallos == []
    assert pred.llamadas == [(101, 102, 30001), (105, 106, 30003), (300401, 300402, 30040)]
    p = previas[0]
    assert (p.fight_id, p.red_fighter_id, p.blue_fighter_id, p.p_red) == (
        30001,
        101,
        102,
        0.6,
    )
    # Same detail shape as fight_forecasts source='model'.
    assert set(p.detail) == {
        "topFeatures",
        "methodPrediction",
        "lowConfidence",
        "modelTrainedAt",
        "context",
    }
    assert p.detail["modelTrainedAt"] == "2026-11-30T00:00:00Z"


def test_un_fallo_se_apunta_y_se_sigue():
    proximos, _ = plan()
    previas, fallos = cprev.compute_previews(proximos, predictor_falso({30003}), None)
    assert [p.fight_id for p in previas] == [30001, 30040]
    assert len(fallos) == 1 and "30003" in fallos[0]


@pytest.mark.parametrize("p", [float("nan"), 1.2, -0.1, None])
def test_una_probabilidad_imposible_es_un_fallo(p):
    proximos, _ = plan()

    def pred(red, blue, fight_id):
        return {"redProbability": p}

    previas, fallos = cprev.compute_previews(proximos[:1], pred, None)
    assert previas == [] and len(fallos) == 1


# --- 3. El SQL que se escribe ----------------------------------------------------
def test_upsert_por_fight_id():
    previa = cprev.Preview(30001, 101, 102, 0.6, {"lowConfidence": False})
    sql, params = cprev.build_upsert(previa)
    plano = " ".join(sql.split()).lower()
    assert plano.startswith(
        "insert into fight_previews (fight_id, red_fighter_id, blue_fighter_id, p_red, detail, computed_at)"
    )
    assert "on conflict (fight_id) do update set" in plano
    for col in ("red_fighter_id", "blue_fighter_id", "p_red", "detail", "computed_at"):
        assert "%s = excluded.%s" % (col, col) in plano, col
    assert "now()" in plano
    assert params[:4] == (30001, 101, 102, 0.6)
    assert json.loads(params[4]) == {"lowConfidence": False}


def test_el_borrado_va_por_ids_y_solo_en_fight_previews():
    sql, params = cprev.build_delete([30002, 30010])
    plano = " ".join(sql.split()).lower()
    assert plano == "delete from fight_previews where fight_id = any(%s)"
    assert params == ([30002, 30010],)


def test_las_columnas_del_script_existen_en_la_037():
    sql = MIGRACION_037.read_text(encoding="utf-8").lower()
    for columna in cprev.UPSERT_COLUMNS:
        assert columna in sql, columna


# --- 5. main(): en seco, --aplicar y los codigos de salida ---------------------
class Base:
    """Fake DB: the candidate fights and whether migration 037 is applied."""

    def __init__(self, fakedb, filas=FILAS, tabla=True):
        self.fakedb = fakedb
        self.filas = list(filas)
        self.tabla = tabla
        self.conexiones: list[tuple[str, bool]] = []
        self.conns = []

    def responder(self, sql, params):
        plano = " ".join(sql.split()).lower()
        if "to_regclass" in plano:
            return [("fight_previews" if self.tabla else None,)]
        if "from fights" in plano:
            return list(self.filas)
        return []

    def connect(self, dsn, readonly):
        self.conexiones.append((dsn, readonly))
        conn = self.fakedb.Connection(self.responder)
        self.conns.append(conn)
        return conn

    def escrituras(self):
        return [s for c in self.conns for s in self.fakedb.mutating_statements(c)]

    def ejecutadas(self):
        return [s for c in self.conns for s in self.fakedb.executed_statements(c)]


@pytest.fixture
def entorno(monkeypatch, tmp_path):
    """No .env anywhere, a URL in the environment and a fake model."""
    from scripts import congelar_pronosticos as cp

    monkeypatch.setattr(cp, "RAIZ", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", "postgres://la-del-entorno")
    pred = predictor_falso()
    monkeypatch.setattr(cprev, "_local_predictor", lambda: (pred, "2026-11-30"))
    monkeypatch.predictor = pred
    return monkeypatch


def correr(base, entorno, *args):
    entorno.setattr(cprev, "_connect", base.connect)
    return cprev.main(list(args), now=AHORA)


def test_en_seco_no_escribe_nada(entorno, fakedb, capsys):
    base = Base(fakedb)
    assert correr(base, entorno) == 0
    assert base.conexiones and all(ro for _dsn, ro in base.conexiones), base.conexiones
    assert base.escrituras() == []
    salida = capsys.readouterr().out
    assert "SIMULACION" in salida
    assert "3 calculados" in salida and "0 escritos" in salida
    assert "30001" in salida


def test_aplicar_escribe_y_borra_con_database_url(entorno, fakedb, capsys):
    base = Base(fakedb)
    assert correr(base, entorno, "--aplicar") == 0
    assert ("postgres://la-del-entorno", False) in base.conexiones
    # Reading still goes through a read-only session.
    assert base.conexiones[0] == ("postgres://la-del-entorno", True)
    escritas = [s.lower() for s in base.escrituras()]
    upserts = [s for s in escritas if s.startswith("insert into fight_previews")]
    borrados = [s for s in escritas if s.startswith("delete from fight_previews")]
    assert len(upserts) == 3 and len(borrados) == 1, escritas
    assert len(escritas) == 4, escritas
    escritora = [c for c, (_d, ro) in zip(base.conns, base.conexiones) if not ro][0]
    assert escritora.commits == 1
    salida = capsys.readouterr().out
    assert "3 calculados" in salida and "3 escritos" in salida
    assert "3 borrados" in salida and "0 fallos" in salida


def test_la_congelada_nunca_se_toca(entorno, fakedb):
    base = Base(fakedb)
    assert correr(base, entorno, "--aplicar") == 0
    assert not [s for s in base.ejecutadas() if "fight_forecasts" in s.lower()]


def test_fallo_parcial_sigue_y_sale_0(entorno, fakedb, capsys):
    entorno.setattr(
        cprev, "_local_predictor", lambda: (predictor_falso({30003}), None)
    )
    base = Base(fakedb)
    assert correr(base, entorno, "--aplicar") == 0
    upserts = [s for s in base.escrituras() if s.lower().startswith("insert")]
    assert len(upserts) == 2
    assert "1 fallos" in capsys.readouterr().out


def test_fallo_total_sale_distinto_de_0_y_no_escribe(entorno, fakedb, capsys):
    entorno.setattr(
        cprev,
        "_local_predictor",
        lambda: (predictor_falso({30001, 30003, 30040}), None),
    )
    base = Base(fakedb)
    assert correr(base, entorno, "--aplicar") != 0
    assert base.escrituras() == []
    assert all(ro for _d, ro in base.conexiones)
    assert "3 fallos" in capsys.readouterr().out


def test_sin_proximos_no_carga_el_modelo(entorno, fakedb, capsys):
    def no_me_llames():
        raise AssertionError("no hay nada que calcular")

    entorno.setattr(cprev, "_local_predictor", no_me_llames)
    base = Base(fakedb, filas=[FILAS[1]])  # only the cancelled one, with preview
    assert correr(base, entorno, "--aplicar") == 0
    (borrado,) = base.escrituras()
    assert borrado.lower().startswith("delete from fight_previews")


def test_aplicar_sin_la_037_aborta(entorno, fakedb, capsys):
    base = Base(fakedb, tabla=False)
    assert correr(base, entorno, "--aplicar") == 1
    assert base.escrituras() == []
    assert "037" in capsys.readouterr().out


def test_en_seco_sin_la_037_ensena_lo_que_haria(entorno, fakedb, capsys):
    base = Base(fakedb, tabla=False)
    assert correr(base, entorno) == 0
    sql = " ".join(base.ejecutadas()).lower()
    # Without the table the candidates query must not mention it.
    consulta = [s for s in base.ejecutadas() if "from fights" in s.lower()][0]
    assert "fight_previews" not in consulta.lower(), sql


def test_sin_database_url_aborta_sin_abrir_nada(monkeypatch, fakedb, tmp_path):
    from scripts import congelar_pronosticos as cp

    monkeypatch.setattr(cp, "RAIZ", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    base = Base(fakedb)
    monkeypatch.setattr(cprev, "_connect", base.connect)
    with pytest.raises(SystemExit):
        cprev.main(["--aplicar"], now=AHORA)
    assert base.conexiones == []


def test_la_ventana_se_pasa_con_dias(entorno, fakedb, capsys):
    base = Base(fakedb)
    assert correr(base, entorno, "--dias", "40") == 0
    assert [c[2] for c in entorno.predictor.llamadas] == [30001, 30003, 30040, 30030]


def test_la_consulta_trae_eventos_de_la_ventana_y_los_que_tienen_previa(
    entorno, fakedb
):
    base = Base(fakedb)
    assert correr(base, entorno) == 0
    cur = [c for conn in base.conns for c in conn.cursors][0]
    consulta = [(s, p) for s, p in cur.executed if "from fights" in s.lower()][0]
    sql, params = consulta
    assert "fight_previews" in sql.lower()
    # The date range is padded around [today, today + dias].
    desde, hasta = params
    assert desde <= date(2026, 12, 8) and hasta >= date(2026, 12, 29)


# --- 6. La migracion y el workflow --------------------------------------------
def _sin_comentarios(sql: str) -> str:
    plano = " ".join(line.split("--", 1)[0] for line in sql.splitlines())
    return " ".join(plano.split()).lower()


def test_migracion_037_aditiva_y_legible_por_la_web():
    plano = _sin_comentarios(MIGRACION_037.read_text(encoding="utf-8"))
    assert plano.startswith("begin;") and plano.endswith("commit;")
    assert "set local lock_timeout" in plano
    assert "create table if not exists fight_previews" in plano
    assert "fight_id integer primary key references fights(id) on delete cascade" in plano
    assert "red_fighter_id integer not null references fighters(id) on delete cascade" in plano
    assert "blue_fighter_id integer not null references fighters(id) on delete cascade" in plano
    assert "p_red >= 0 and p_red <= 1" in plano
    assert "detail jsonb not null default '{}'::jsonb" in plano
    assert "computed_at timestamptz not null default now()" in plano
    assert "check (red_fighter_id <> blue_fighter_id)" in plano
    assert "comment on table fight_previews" in plano
    assert "grant select on table fight_previews to mma_app_readonly" in plano
    for peligrosa in ("drop table", "delete from", "update ", "truncate", "alter table fights"):
        assert peligrosa not in plano, peligrosa


def test_migracion_037_no_da_nada_al_servicio_de_prediccion():
    plano = _sin_comentarios(MIGRACION_037.read_text(encoding="utf-8"))
    assert "mma_prediction_ro" not in plano


def test_migracion_037_explica_que_la_congelada_manda():
    cabecera = MIGRACION_037.read_text(encoding="utf-8").split("BEGIN;")[0]
    assert "fight_forecasts" in cabecera
    assert "CASCADE" in cabecera
    assert "calcular_previas" in cabecera


def _workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_workflow_cada_dia_a_las_0600_utc_y_a_mano():
    wf = _workflow()
    disparos = wf.get("on", wf.get(True))  # PyYAML reads `on:` as True
    assert [c["cron"] for c in disparos["schedule"]] == ["0 6 * * *"]
    assert "workflow_dispatch" in disparos
    assert wf["concurrency"]["cancel-in-progress"] is False


def test_workflow_usa_el_secreto_y_aplica():
    texto = WORKFLOW.read_text(encoding="utf-8")
    pasos = [p for job in _workflow()["jobs"].values() for p in job["steps"]]
    corre = [p for p in pasos if "scripts.calcular_previas" in p.get("run", "")]
    assert len(corre) == 1, pasos
    assert "python -m scripts.calcular_previas --aplicar" in corre[0]["run"]
    assert corre[0]["env"]["DATABASE_URL"] == "${{ secrets.DATABASE_URL }}"
    # The model needs the service stack (joblib, xgboost), not the scrapers'.
    assert "requirements-service.txt" in texto


def test_el_aviso_de_fallo_vigila_el_workflow():
    nombre = _workflow()["name"]
    notify = yaml.safe_load(NOTIFY.read_text(encoding="utf-8"))
    vigilados = notify.get("on", notify.get(True))["workflow_run"]["workflows"]
    assert nombre in vigilados
