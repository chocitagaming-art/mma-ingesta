# -*- coding: utf-8 -*-
"""La velada se congela sola (sola-7): scripts/congelar_velada.py.

Sin red y sin base de verdad: la conexion y el predictor son de mentira. Las
pruebas del INSERT con guarda contra un PostgreSQL real van al final y solo
corren con TEST_DATABASE_URL (el CI la pone; nunca es la de produccion).
"""

from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from scripts import calcular_previas as cprev
from scripts import congelar_pronosticos as cp
from scripts import congelar_velada as cv

RAIZ = Path(__file__).resolve().parents[1]
WORKFLOW = RAIZ / ".github" / "workflows" / "freeze-forecasts.yml"
NOTIFY = RAIZ / ".github" / "workflows" / "notify-on-failure.yml"
WORKER = RAIZ / "despertador" / "worker.js"


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


# The 16-ene-2027 card: prelims Saturday 22:00Z, main card Sunday 01:00Z.
VIERNES = utc(2027, 1, 15, 20, 1)
SABADO = utc(2027, 1, 16, 10, 1)
TIEMPOS = (date(2027, 1, 16), utc(2027, 1, 17, 1), utc(2027, 1, 16, 22), None)


def fila(fid, red=1, blue=2, *, status=None, winner=None, method=None,
         odds=(1.5, 2.6), event=1104, tiempos=TIEMPOS):
    """One row as CARDS_SQL returns it."""
    return (event, "UFC prueba", *tiempos, fid, red, blue, "Rojo", "Azul",
            status, winner, method, *odds)


def vacia(event=1104, tiempos=TIEMPOS):
    return (event, "UFC prueba", *tiempos) + (None,) * 10


class Base:
    """Fake DB shared by the read and the write connection."""

    def __init__(self, filas, existing=None, tabla=True, rechaza=()):
        self.filas, self.existing = filas, existing or {}
        self.tabla, self.rechaza = tabla, set(rechaza)
        self.escritas, self.commits, self.abiertas = [], 0, []
        self.al_escribir = None

    def connect(self, dsn, readonly):
        self.abiertas.append((dsn, readonly))
        return Conexion(self)


class Conexion:
    def __init__(self, base):
        self.base, self.fila = base, None

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        if sql.lstrip().startswith("INSERT"):
            key = (params[0], params[1])
            if key in self.base.rechaza:
                self.fila = None
            else:
                self.base.escritas.append(params)
                self.fila = (params[0],)

    def fetchall(self):
        return self.base.filas

    def fetchone(self):
        return self.fila

    def commit(self):
        self.base.commits += 1
        self.base.existing = {
            **self.base.existing,
            **{(p[0], p[1]): (p[2], p[3]) for p in self.base.escritas},
        }
        if self.base.al_escribir:
            self.base.al_escribir(self.base)

    def close(self):
        pass


@pytest.fixture
def correr(monkeypatch):
    def _correr(
        filas, now, *argv, existing=None, predictor=None, carga=None, al_escribir=None, **kw
    ):
        base = Base(filas, existing, **kw)
        base.al_escribir = al_escribir
        cargas = []

        def local():
            cargas.append(1)
            if carga:
                raise carga
            return (predictor or (lambda r, b, f: {"redProbability": 0.6})), "2026-06-27"

        monkeypatch.setattr(cv, "_dsn", lambda owner: "postgresql://u@h/db")
        monkeypatch.setattr(cv, "_connect", base.connect)
        monkeypatch.setattr(cv, "_table_exists", lambda cur: base.tabla)
        monkeypatch.setattr(cv, "_existing", lambda cur, ids: base.existing)
        monkeypatch.setattr(cv, "_local_predictor", local)
        base.codigo = cv.main(list(argv), now=now)
        base.cargas = len(cargas)
        base.claves = [(p[0], p[1]) for p in base.escritas]
        return base

    return _correr


def guardada(red=1, blue=2):
    return (red, blue, 0.6, None, {}, VIERNES, "viernes")


# --- 1. Que se congela y cuando ---------------------------------------------
def test_el_viernes_congela_modelo_y_casas_de_toda_la_velada(correr):
    b = correr([fila(10), fila(11, 3, 4)], VIERNES, "--aplicar")
    assert b.codigo == 0
    assert b.claves == [(10, "model"), (10, "casas"), (11, "model"), (11, "casas")]
    assert b.commits == 1 and b.cargas == 1
    assert {p[-4] for p in b.escritas} == {"viernes"}


def test_sin_velada_no_hace_nada_y_sale_en_verde(correr):
    # The card is two weeks away.
    b = correr([fila(10)], utc(2027, 1, 1, 20), "--aplicar")
    assert (b.codigo, b.escritas, b.cargas) == (0, [], 0)
    assert len(b.abiertas) == 1


@pytest.mark.parametrize("now", [utc(2027, 1, 16, 22), utc(2027, 1, 17, 0)])
def test_velada_empezada_por_hora_no_se_congela_y_avisa_de_que_se_perdio(correr, now):
    b = correr([fila(10)], now, "--aplicar")
    assert (b.codigo, b.escritas) == (1, [])


def test_un_cron_tardio_sobre_una_velada_ya_congelada_sale_en_verde(correr):
    existing = {(10, "model"): guardada(), (10, "casas"): guardada()}
    filas = [fila(10, winner=1, method="KO/TKO")]
    b = correr(filas, utc(2027, 1, 17, 3), "--aplicar", existing=existing)
    assert (b.codigo, b.escritas) == (0, [])


def test_una_velada_perdida_deja_de_avisar_a_las_36_h(correr):
    assert correr([fila(10)], utc(2027, 1, 17, 21), "--aplicar").codigo == 1
    assert correr([fila(10)], utc(2027, 1, 22, 20), "--aplicar").codigo == 0


@pytest.mark.parametrize("res", [{"winner": 3}, {"method": "Decision - Draw"}])
def test_velada_con_un_resultado_no_se_congela_y_avisa(correr, res):
    # The stored start time is still ahead: the result says it has begun.
    b = correr([fila(10), fila(11, 3, 4, **res)], VIERNES, "--aplicar")
    assert (b.codigo, b.escritas) == (1, [])


def test_el_domingo_avisa_del_combate_que_entro_el_sabado_por_la_tarde(correr):
    existing = {(10, "model"): guardada(), (10, "casas"): guardada()}
    domingo = utc(2027, 1, 17, 14)
    hecha = fila(10, winner=1, method="KO/TKO")
    assert correr([hecha], domingo, "--aplicar", existing=existing).codigo == 0
    b = correr([hecha, fila(12, 5, 6)], domingo, "--aplicar", existing=existing)
    assert (b.codigo, b.escritas) == (1, [])


def test_el_veredicto_usa_la_hora_a_la_que_acaba(correr, monkeypatch):
    # Starts at 09:59, ends at 10:02: the 10:00 pass is not left any more.
    class Reloj(datetime):
        horas = [utc(2027, 1, 16, 9, 59), utc(2027, 1, 16, 10, 2)]

        @classmethod
        def now(cls, tz=None):
            return cls.horas.pop(0)

    monkeypatch.setattr(cv, "datetime", Reloj)
    assert correr([fila(10, odds=(None, None))], None, "--aplicar").codigo == 1


def test_un_combate_cancelado_no_se_congela(correr):
    b = correr([fila(10), fila(11, 3, 4, status="cancelled")], VIERNES, "--aplicar")
    assert {k[0] for k in b.claves} == {10}


def test_velada_cancelada_entera_no_es_un_fallo(correr):
    b = correr([fila(10, status="cancelled")], SABADO, "--aplicar")
    assert (b.codigo, b.escritas) == (0, [])


# --- 2. Lo que falta no frena, y el sabado se reintenta ----------------------
def test_rival_sin_confirmar_no_frena_a_los_demas(correr, capsys):
    filas = [fila(10, 1, None), fila(11, 3, 4)]
    b = correr(filas, VIERNES, "--aplicar")
    assert b.codigo == 0, "el viernes solo se apunta: queda la pasada del sabado"
    assert {k[0] for k in b.claves} == {11}
    salida = capsys.readouterr().out
    assert "rival sin confirmar" in salida and "2027-01-16 10:00 UTC" in salida
    assert correr(filas, SABADO, "--aplicar").codigo == 1, "el sabado ya no queda otra"


@pytest.mark.parametrize("odds", [(None, None), (1.5, None)])
def test_sin_cuota_se_guarda_el_modelo_y_el_sabado_sale_en_rojo(correr, odds):
    b = correr([fila(10, odds=odds)], VIERNES, "--aplicar")
    assert (b.codigo, b.claves) == (0, [(10, "model")])
    b = correr([fila(10, odds=odds)], SABADO, "--aplicar")
    assert (b.codigo, b.claves) == (1, [(10, "model")])


def test_cartelera_vacia_avisa_el_sabado(correr):
    assert correr([vacia()], VIERNES, "--aplicar").codigo == 0
    assert correr([vacia()], SABADO, "--aplicar").codigo == 1


def test_el_sabado_solo_escribe_lo_que_falta(correr):
    existing = {(10, "model"): guardada(), (10, "casas"): guardada()}
    b = correr([fila(10), fila(12, 5, 6)], SABADO, "--aplicar", existing=existing)
    assert b.codigo == 0
    assert b.claves == [(12, "model"), (12, "casas")]
    assert {p[-4] for p in b.escritas} == {"sabado"}


def test_repetir_la_pasada_ni_escribe_ni_carga_el_modelo(correr):
    # Moved odds do not matter: what is frozen stays.
    existing = {(10, "model"): guardada(), (10, "casas"): guardada(2, 1)}
    b = correr([fila(10, odds=(3.0, 1.4))], SABADO, "--aplicar", existing=existing)
    assert (b.codigo, b.escritas, b.cargas) == (0, [], 0)
    assert all(ro for _dsn, ro in b.abiertas), "no abre la conexion de escritura"


def test_velada_del_viernes_noche_no_espera_al_sabado(correr):
    tiempos = (date(2027, 1, 15), utc(2027, 1, 16, 2), utc(2027, 1, 15, 23), None)
    b = correr([fila(10, 1, None, tiempos=tiempos)], VIERNES, "--aplicar")
    assert b.codigo == 1


# --- 3. Fallos ---------------------------------------------------------------
def test_si_el_modelo_falla_en_uno_guarda_el_resto_y_sale_en_rojo(correr):
    def predictor(r, b, f):
        if f == 10:
            raise KeyError("sin historial")
        return {"redProbability": 0.6}

    b = correr([fila(10), fila(11, 3, 4)], VIERNES, "--aplicar", predictor=predictor)
    assert b.codigo == 1
    assert b.claves == [(10, "casas"), (11, "model"), (11, "casas")]


@pytest.mark.parametrize("p", [float("nan"), 1.2, None])
def test_una_probabilidad_imposible_no_se_guarda(correr, p):
    b = correr([fila(10)], VIERNES, "--aplicar", predictor=lambda *a: {"redProbability": p})
    assert (b.codigo, b.claves) == (1, [(10, "casas")])


def test_si_el_modelo_no_carga_las_casas_se_guardan_y_no_se_reintenta(correr):
    b = correr([fila(10), fila(11, 3, 4)], VIERNES, "--aplicar", carga=OSError("sin modelo"))
    assert (b.codigo, b.cargas) == (1, 1)
    assert b.claves == [(10, "casas"), (11, "casas")]


def test_lo_congelado_de_otra_pareja_no_se_toca_y_avisa(correr):
    existing = {(10, "model"): guardada(1, 99), (10, "casas"): guardada()}
    b = correr([fila(10)], VIERNES, "--aplicar", existing=existing)
    assert (b.codigo, b.escritas) == (1, [])


def test_lo_que_cambia_mientras_se_calcula_cuenta_como_que_falta(correr, capsys):
    b = correr([fila(10)], SABADO, "--aplicar", rechaza=[(10, "model")])
    assert (b.codigo, b.claves) == (1, [(10, "casas")])
    assert "ESCRITO: 1 filas" in capsys.readouterr().out


def test_si_otro_lo_congelo_mientras_tanto_no_hay_falsa_alarma(correr):
    def a_mano(base):
        base.existing[(10, "model")] = guardada()

    b = correr([fila(10)], SABADO, "--aplicar", rechaza=[(10, "model")], al_escribir=a_mano)
    assert b.codigo == 0


def test_si_se_cancela_mientras_tanto_no_hay_falsa_alarma(correr):
    def cancela(base):
        base.filas = [fila(10), fila(11, 3, 4, status="cancelled")]

    b = correr([fila(10), fila(11, 3, 4)], SABADO, "--aplicar",
               rechaza=[(11, "model"), (11, "casas")], al_escribir=cancela)
    assert b.codigo == 0


def test_un_combate_anadido_mientras_se_calcula_no_se_pierde_en_silencio(correr):
    def anade(base):
        base.filas = [fila(10), fila(12, 5, 6)]

    assert correr([fila(10)], SABADO, "--aplicar", al_escribir=anade).codigo == 1
    # On Friday the Saturday pass will pick it up.
    assert correr([fila(10)], VIERNES, "--aplicar", al_escribir=anade).codigo == 0


def test_sin_la_tabla_aborta(correr):
    b = correr([fila(10)], VIERNES, "--aplicar", tabla=False)
    assert (b.codigo, b.escritas) == (1, [])


# --- 4. En seco y limites ----------------------------------------------------
def test_en_seco_no_abre_la_conexion_de_escritura(correr):
    b = correr([fila(10)], VIERNES)
    assert b.codigo == 0
    assert [ro for _dsn, ro in b.abiertas] == [True]


def test_con_aplicar_no_se_puede_ampliar_la_ventana(correr):
    with pytest.raises(SystemExit):
        correr([fila(10)], utc(2026, 12, 26), "--aplicar", "--horas", "600")


def test_bases_distintas_aborta_sin_abrir_nada(monkeypatch):
    monkeypatch.setattr(cv, "_dsn", lambda owner: "postgresql://u@%s/db" % ("a" if owner else "b"))
    monkeypatch.setattr(cv, "_connect", lambda *a, **k: pytest.fail("no se abre nada"))
    assert cv.main(["--aplicar"], now=VIERNES) == 1


@pytest.mark.parametrize("now, siguiente", [
    (utc(2027, 1, 15, 19, 59), utc(2027, 1, 15, 20)),
    (VIERNES, utc(2027, 1, 16, 10)),
    (SABADO, utc(2027, 1, 22, 20)),
    (utc(2027, 1, 18, 9), utc(2027, 1, 22, 20)),
])
def test_la_siguiente_pasada(now, siguiente):
    assert cv.next_pass(now) == siguiente


# --- 5. El workflow y el despertador -----------------------------------------
def test_las_pasadas_son_las_del_despertador():
    dias = {"VIERNES": 4, "SABADO": 5}
    codigo = WORKER.read_text(encoding="utf-8")
    assert 'const CONGELAR = "%s"' % WORKFLOW.name in codigo
    huecos = re.findall(r"^\s*\[CONGELAR, (\w+), (\d+)\]", codigo, re.M)
    assert tuple((dias[d], int(h)) for d, h in huecos) == cv.PASSES


def test_el_workflow_aplica_y_su_fallo_avisa():
    datos = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    paso = datos["jobs"]["freeze"]["steps"][-1]
    assert paso["run"] == "python -m scripts.congelar_velada --aplicar"
    assert set(paso["env"]) == {"DATABASE_URL", "DATABASE_URL_OWNER"}
    aviso = yaml.safe_load(NOTIFY.read_text(encoding="utf-8"))
    crones = [c["cron"] for c in datos.get("on", datos.get(True))["schedule"]]
    assert crones == ["15 20 * * 5", "15 10 * * 6", "15 10 * * 0"]
    vigilados = aviso.get("on", aviso.get(True))["workflow_run"]["workflows"]
    assert datos["name"] in vigilados


# --- 6. El INSERT con guarda, en un PostgreSQL de verdad ---------------------
TEST_DB = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture
def pg():
    if not TEST_DB:
        pytest.skip("sin TEST_DATABASE_URL")
    if not re.search(r"@(localhost|127\.0\.0\.1)[:/]", TEST_DB):
        pytest.fail("TEST_DATABASE_URL no es local: no se toca")
    import psycopg2

    conn = psycopg2.connect(TEST_DB)
    try:
        cur = conn.cursor()
        # TEMP tables shadow the real ones for this transaction only.
        cur.execute(
            """
            CREATE TEMP TABLE events (id int, event_date date, start_time timestamptz,
                prelims_time timestamptz, early_prelims_time timestamptz) ON COMMIT DROP;
            CREATE TEMP TABLE fights (id int, event_id int, fighter_red_id int,
                fighter_blue_id int, status text, winner_id int, method text) ON COMMIT DROP;
            CREATE TEMP TABLE fight_forecasts (fight_id int, source text, red_fighter_id int,
                blue_fighter_id int, p_red numeric, reason text, detail jsonb,
                frozen_at timestamptz, origin text, PRIMARY KEY (fight_id, source)) ON COMMIT DROP;
            INSERT INTO events VALUES (1, CURRENT_DATE + 1, NOW() + INTERVAL '26 hours',
                NOW() + INTERVAL '23 hours', NULL);
            INSERT INTO fights VALUES (10, 1, 1, 2, NULL, NULL, NULL), (11, 1, 3, 4, NULL, NULL, NULL);
            """
        )
        yield cur
    finally:
        conn.rollback()
        conn.close()


def _congela(cur, p=0.6):
    fc = cp.Forecast(10, "model", 1, 2, p, None, {"a": "50 %"}, "viernes")
    cur.execute(*cv.build_guarded_insert(fc))
    return cur.fetchone()


def test_pg_escribe_una_vez_y_nunca_sobrescribe(pg):
    assert _congela(pg) == (10,)
    assert _congela(pg, p=0.9) is None
    pg.execute("SELECT p_red, origin, detail->>'a', frozen_at IS NOT NULL FROM fight_forecasts")
    (p, origen, detalle, hora), = pg.fetchall()
    assert (float(p), origen, detalle, hora) == (0.6, "viernes", "50 %", True)


def test_pg_la_hora_no_se_queda_parada_dentro_de_la_transaccion(pg):
    # NOW() is the start of the transaction; the card begins 200 ms after it.
    pg.execute(
        "UPDATE events SET prelims_time = NULL, start_time = NOW() + INTERVAL '200 ms';"
        " SELECT pg_sleep(0.4)"
    )
    assert _congela(pg) is None


@pytest.mark.parametrize("cambio", [
    "UPDATE fights SET fighter_blue_id = 9 WHERE id = 10",
    "UPDATE fights SET status = 'cancelled' WHERE id = 10",
    "UPDATE fights SET method = 'KO/TKO' WHERE id = 11",
    "UPDATE events SET prelims_time = NOW() - INTERVAL '1 minute', start_time = NOW() + INTERVAL '3 hours'",
    "UPDATE events SET start_time = NULL, prelims_time = NULL, event_date = (NOW() AT TIME ZONE 'UTC')::date",
])
def test_pg_la_guarda_frena_lo_que_cambio_mientras_se_calculaba(pg, cambio):
    pg.execute(cambio)
    assert _congela(pg) is None
    pg.execute("SELECT count(*) FROM fight_forecasts")
    assert pg.fetchone() == (0,)


def test_la_hora_de_inicio_es_la_misma_regla_que_las_previas():
    c = cprev.candidates_from_rows([
        (1, 2, 3, 4, "a", "b", None, None, None, *TIEMPOS, None)
    ])[0]
    assert cv.cards_from_rows([fila(10)])[0].start == cprev.event_start(c) == utc(2027, 1, 16, 22)
    assert cv.cards_from_rows([fila(10)])[0].start - VIERNES < timedelta(hours=cv.DEFAULT_HOURS)
