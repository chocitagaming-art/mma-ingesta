# -*- coding: utf-8 -*-
"""Congelar los pronosticos de una velada (p-1), con red debajo.

QUE SE FIJA AQUI. `scripts/congelar_pronosticos.py` guarda, ANTES de la velada,
las tres cifras de cada combate (la nuestra, la del modelo y la de las casas)
en `fight_forecasts` (migracion 035). Lo guardado no se toca: es la unica forma
honrada de medir despues cuanto acertamos. Las redes que se prueban:

  1. las casas van SIN margen (1/cuota normalizado), como la web las ensena;
  2. la linea «Cifras» de la pagina publicada se lee bien venga primero el
     rojo o el azul, y con decimales;
  3. una pareja guardada al reves se le da la vuelta; una pareja AJENA en ese
     fight_id se descarta con aviso (los fight_id barajados de i5);
  4. un «a la par» (p = 0,5) NUNCA suma como acierto, y un combate sin ganador
     (empate, sin resultado) no entra en n;
  5. las canceladas no se congelan, y una velada ya empezada tampoco: eso ya no
     seria un pronostico;
  6. lo congelado es INMUTABLE: sin --reemplazar se inserta con DO NOTHING y se
     avisa de la fila «distinta»;
  7. sin --aplicar nunca se abre una conexion de escritura, y --aplicar exige
     DATABASE_URL_OWNER (no cae al rol de solo lectura).

NI RED NI POSTGRES. La conexion se falsea con el `fakedb` de conftest y el
entorno se simula: una bateria que abre un socket a Neon con un .env delante
escribe en PRODUCCION (ya paso).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts import congelar_pronosticos as cp

RAIZ = Path(__file__).resolve().parents[1]
MIGRACION_035 = RAIZ / "db" / "migrations" / "035_fight_forecasts.sql"


# --- 1. Casas sin margen -----------------------------------------------------
def test_quitar_margen():
    assert cp.devig(1.6, 2.374) == pytest.approx(0.5974, abs=5e-5)
    assert cp.devig(1.9, 1.9) == 0.5
    assert cp.devig(None, 2.0) is None
    assert cp.devig(1.5, 0) is None


# --- 2. Nivel de confianza (se mira max(p, 1 - p)) -----------------------------
@pytest.mark.parametrize(
    "p, nivel",
    [
        (0.70, "alta"),
        (0.65, "alta"),
        (0.35, "alta"),  # 65 % del azul
        (0.64, "media"),
        (0.56, "media"),
        (0.44, "media"),
        (0.55, "pareja"),
        (0.45, "pareja"),
        (0.50, "pareja"),
    ],
)
def test_nivel(p, nivel):
    assert cp.level(p) == nivel


# --- 3. La linea «Cifras» de la pagina publicada ------------------------------
def test_cifras_rojo_primero():
    texto = (
        "Cortes Acosta 65&nbsp;%: KO/TKO 43&nbsp;%, decisión 21&nbsp;%, sumisión 1&nbsp;%. "
        "Walker 35&nbsp;%: KO/TKO 24&nbsp;%, decisión 9&nbsp;%, sumisión 2&nbsp;%. "
        "Llega a los puntos: 30&nbsp;%. Más de 1,5 asaltos: 62,5&nbsp;%."
    )
    leido = cp.parse_cifras(texto, "Waldo Cortes Acosta", "Johnny Walker")
    assert leido["p_red"] == pytest.approx(0.65)
    # Same shape as ours_methods in medicion_*.json: name, p and the three methods.
    assert leido["methods"]["red"] == {
        "name": "Cortes Acosta",
        "p": 0.65,
        "ko": 0.43,
        "dec": 0.21,
        "sub": 0.01,
    }
    assert leido["methods"]["blue"]["p"] == pytest.approx(0.35)


def test_cifras_azul_primero():
    texto = (
        "Duncan 40 %: decisión 20 %, KO/TKO 12 %, sumisión 8 %. "
        "Dober 60 %: KO/TKO 40 %, decisión 15 %, sumisión 5 %."
    )
    leido = cp.parse_cifras(texto, "Drew Dober", "Chris Duncan")
    assert leido["p_red"] == pytest.approx(0.60)


def test_cifras_con_decimales():
    texto = (
        "Suarez 65&nbsp;%: decisión 46&nbsp;%, sumisión 12&nbsp;%, KO/TKO 7&nbsp;%. "
        "Jandiroba 35&nbsp;%: decisión 25&nbsp;%, sumisión 7,5&nbsp;%, KO/TKO 2,5&nbsp;%. "
        "Llega a los puntos: 71&nbsp;%."
    )
    leido = cp.parse_cifras(texto, "Tatiana Suarez", "Virna Jandiroba")
    assert leido["p_red"] == pytest.approx(0.65)
    assert leido["methods"]["blue"]["sub"] == pytest.approx(0.075)
    assert leido["methods"]["blue"]["ko"] == pytest.approx(0.025)


def test_cifras_con_acentos_que_la_base_no_lleva():
    # La pagina dice «Kondratavičius» y la base «Mantas Kondratavicius».
    texto = (
        "Kondratavičius 72&nbsp;%: KO/TKO 41&nbsp;%, decisión 25&nbsp;%, sumisión 6&nbsp;%. "
        "Petroski 28&nbsp;%: decisión 15&nbsp;%, sumisión 9&nbsp;%, KO/TKO 4&nbsp;%."
    )
    leido = cp.parse_cifras(texto, "Mantas Kondratavicius", "Andre Petroski")
    assert leido["p_red"] == pytest.approx(0.72)


def test_cifras_que_no_suman_100_se_rechazan():
    texto = (
        "Gane 62 %: KO/TKO 35 %, decisión 23 %, sumisión 4 %. "
        "Hokit 30 %: KO/TKO 20 %, decisión 6 %, sumisión 4 %."
    )
    with pytest.raises(ValueError):
        cp.parse_cifras(texto, "Ciryl Gane", "Josh Hokit")


# --- 4. Esquinas: al reves se da la vuelta, ajena se descarta ------------------
def test_pareja_al_reves():
    # Guardado rojo 6238 / azul 6836; la base los da cambiados.
    assert cp.align(6238, 6836, 0.65, 6836, 6238) == pytest.approx(0.35)
    assert cp.align(6238, 6836, 0.65, 6238, 6836) == pytest.approx(0.65)


def test_pareja_ajena():
    assert cp.align(6238, 6836, 0.65, 6238, 9999) is None


def _pelea(fid, red_id, blue_id, red, blue, **extra):
    datos = dict(
        id=fid,
        event_id=1095,
        red_id=red_id,
        blue_id=blue_id,
        red_name=red,
        blue_name=blue,
        status=None,
        winner_id=None,
        method=None,
        odds_red=None,
        odds_blue=None,
    )
    datos.update(extra)
    return cp.DbFight(**datos)


def test_reconcile_da_la_vuelta_y_descarta_la_ajena():
    peleas = {
        16295: _pelea(16295, 6836, 6238, "Johnny Walker", "Waldo Cortes Acosta"),
        18694: _pelea(18694, 6699, 7777, "Tatiana Suarez", "Otra Rival"),
    }
    pronos = [
        cp.Forecast(16295, "ours", 6238, 6836, 0.65, None, {}, "viernes"),
        cp.Forecast(18694, "ours", 6699, 6338, 0.65, None, {}, "viernes"),
    ]
    quedan, avisos = cp.reconcile(pronos, peleas)
    assert [(f.fight_id, f.red_fighter_id, f.blue_fighter_id) for f in quedan] == [
        (16295, 6836, 6238)
    ]
    assert quedan[0].p_red == pytest.approx(0.35)
    assert any("18694" in a and "ajena" in a for a in avisos), avisos


def test_reconcile_reubica_una_pareja_barajada_dentro_del_evento():
    # i5: el fight_id guardado ahora es otra pareja, pero la nuestra sigue en el
    # evento con otro id. Se mueve a su id de hoy, con aviso.
    peleas = {
        18696: _pelea(18696, 6331, 7277, "Seokhyeon Ko", "Wellington Turman"),
        18705: _pelea(18705, 6321, 9114, "Billy Elekana", "Lucas Fernando"),
    }
    pronos = [cp.Forecast(18696, "model", 6321, 9114, 0.4038, None, {}, "archivo")]
    quedan, avisos = cp.reconcile(pronos, peleas)
    assert [(f.fight_id, f.p_red) for f in quedan] == [(18705, 0.4038)]
    assert any("18696" in a and "18705" in a for a in avisos), avisos


def test_reconcile_por_nombres_cuando_no_hay_ids():
    peleas = {17860: _pelea(17860, 6961, 6665, "Renato Moicano", "Tom Nolan")}
    pronos = [
        cp.Forecast(
            17860,
            "ours",
            None,
            None,
            0.49,
            None,
            {},
            "archivo",
            red_name="Tom Nolan",
            blue_name="Renato Moicano",
        )
    ]
    quedan, _ = cp.reconcile(pronos, peleas)
    assert quedan[0].red_fighter_id == 6961 and quedan[0].p_red == pytest.approx(0.51)


# --- 5. Los ficheros del modelo de la 1095 llevan los ids del 4-nov ------------
def test_idmap_1095():
    modelo = {
        "redProbability": 0.4038130180250112,
        "context": {"anchorFightId": 18697},
        "fighters": {"red": {"id": 6321}, "blue": {"id": 9114}},
    }
    por_combate = cp.model_files_by_fight(
        [("modelo_18697.json", modelo)], {"18697": 18696}
    )
    assert list(por_combate) == [18696]
    assert por_combate[18696][0] is modelo


def test_idmap_sin_entrada_deja_el_id():
    modelo = {
        "context": {"anchorFightId": 18704},
        "fighters": {"red": {"id": 1}, "blue": {"id": 2}},
    }
    assert list(
        cp.model_files_by_fight(
            [("modelo_18704_bashi-calderon.json", modelo)], {"18697": 18696}
        )
    ) == [18704]


# --- 6. Medir: a la par no suma, sin ganador no cuenta -------------------------
def test_a_la_par_no_suma():
    res = cp.score([(0.5, 1), (0.5, 0), (0.6, 1)])
    assert res["n"] == 3 and res["hits"] == 1 and res["ties"] == 2


def test_sin_ganador_fuera():
    # 18253 Medic-Holland: M-DEC empate mayoritario, sin winner_id.
    res = cp.score([(0.6, None), (0.6, 1)])
    assert res["n"] == 1 and res["hits"] == 1


def test_red_won_de_la_base():
    assert cp.red_won(_pelea(1, 10, 20, "A", "B", winner_id=10)) == 1
    assert cp.red_won(_pelea(1, 10, 20, "A", "B", winner_id=20)) == 0
    assert (
        cp.red_won(_pelea(1, 10, 20, "A", "B", winner_id=None, method="M-DEC")) is None
    )


# Filas copiadas de docs/ARCHIVO/veladas/prediccion-1099/medicion_1099.json:
# (fight_id, ours, red_won). Su resumen dice 9 de 12 y Brier 0.1599.
FILAS_1099 = [
    (17860, 0.51, 0),
    (20475, 0.30, 0),
    (20477, 0.44, 0),
    (18685, 0.30, 0),
    (18689, 0.66, 1),
    (20480, 0.62, 0),
    (18688, 0.57, 1),
    (18691, 0.44, 1),
    (20478, 0.75, 1),
    (16869, 0.31, 0),
    (18686, 0.31, 0),
    (16868, 0.82, 1),
]


def test_medir_reproduce_1099():
    res = cp.score([(p, y) for _fid, p, y in FILAS_1099])
    assert (res["n"], res["hits"], res["ties"]) == (12, 9, 0)
    assert round(res["brier"], 4) == 0.1599


# --- 7. Que se congela y que no ----------------------------------------------
def test_cancelada_fuera():
    peleas = {
        1: _pelea(1, 10, 20, "A Uno", "B Dos", odds_red=1.5, odds_blue=2.6),
        2: _pelea(
            2,
            30,
            40,
            "C Tres",
            "D Cuatro",
            odds_red=1.8,
            odds_blue=2.0,
            status="cancelled",
        ),
    }
    casas = cp.freeze_casas(peleas, "viernes")
    assert [f.fight_id for f in casas] == [1]
    quedan, avisos = cp.reconcile(
        [cp.Forecast(2, "ours", 30, 40, 0.6, None, {}, "x")], peleas
    )
    assert quedan == [] and any("cancelada" in a for a in avisos)


def test_casas_sin_cuota_no_se_congela():
    peleas = {1: _pelea(1, 10, 20, "A Uno", "B Dos", odds_red=None, odds_blue=None)}
    assert cp.freeze_casas(peleas, "viernes") == []


def test_casas_guarda_las_cuotas_brutas():
    peleas = {1: _pelea(1, 10, 20, "A Uno", "B Dos", odds_red=1.6, odds_blue=2.374)}
    (f,) = cp.freeze_casas(peleas, "viernes")
    assert f.p_red == pytest.approx(0.5974, abs=5e-5)
    assert f.detail["cuotas"] == {"red": 1.6, "blue": 2.374}
    assert (f.red_fighter_id, f.blue_fighter_id, f.source) == (10, 20, "casas")


def test_modelo_usa_el_ancla_del_combate():
    peleas = {7: _pelea(7, 10, 20, "A Uno", "B Dos")}
    llamadas = []

    def predictor(red, blue, fight_id):
        llamadas.append((red, blue, fight_id))
        return {
            "redProbability": 0.61,
            "topFeatures": [{"name": "reach_cm_diff"}],
            "methodPrediction": {"predicted": "decision"},
            "lowConfidence": True,
            "context": {"anchor": "fight", "anchorFightId": 7},
        }

    (f,) = cp.freeze_model(peleas, predictor, "2026-11-20", "viernes")
    assert llamadas == [(10, 20, 7)]
    assert f.p_red == 0.61 and f.detail["lowConfidence"] is True
    assert f.detail["modelTrainedAt"] == "2026-11-20"
    assert f.detail["topFeatures"] == [{"name": "reach_cm_diff"}]


def test_nuestro_desde_fichero():
    payload = {
        "fights": [
            {
                "fight_id": 7,
                "red_fighter_id": 10,
                "blue_fighter_id": 20,
                "p_red": 0.65,
                "reason": "Invicto (13-0-0).",
            }
        ]
    }
    (f,) = cp.freeze_ours(payload, "viernes")
    assert (f.fight_id, f.source, f.p_red, f.reason) == (
        7,
        "ours",
        0.65,
        "Invicto (13-0-0).",
    )
    with pytest.raises(ValueError):
        cp.freeze_ours({"fights": [dict(payload["fights"][0], p_red=1.2)]}, "viernes")


# --- 8. main(): lo que escribe y, sobre todo, lo que no ------------------------
FILAS_1105 = [
    # (id, event_id, red_id, blue_id, red_name, blue_name, status, winner_id, method, odds_red, odds_blue)
    (
        21251,
        1105,
        1807,
        7007,
        "Bruno Silva",
        "Otro Rival",
        None,
        None,
        None,
        1.6,
        2.374,
    ),
    (22143, 1105, 501, 502, "Daniyalbekov", "Bryczek", None, None, None, None, None),
]


# A row as _existing() SELECTs it: (fight_id, source, red, blue, p_red, reason,
# detail, frozen_at, origin). RESTO = everything after p_red, for a plain row.
CONGELADO_EL = datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc)
RESTO = (None, {}, CONGELADO_EL, "viernes")


def congelada(fc, **cambios):
    """The stored row for a Forecast, with some columns changed."""
    fila = dict(
        fight_id=fc.fight_id,
        source=fc.source,
        red=fc.red_fighter_id,
        blue=fc.blue_fighter_id,
        p_red=fc.p_red,
        reason=fc.reason,
        detail=fc.detail,
        frozen_at=CONGELADO_EL,
        origin=fc.origin,
    )
    fila.update(cambios)
    return tuple(fila.values())


class Base:
    """Fake DB: fights of the event and, optionally, rows already frozen."""

    def __init__(self, fakedb, filas=FILAS_1105, congeladas=(), tabla=True):
        self.fakedb = fakedb
        self.filas = list(filas)
        self.congeladas = list(congeladas)
        self.tabla = tabla
        self.conexiones: list[tuple[str, bool]] = []
        self.conns = []

    def responder(self, sql, params):
        plano = " ".join(sql.split()).lower()
        if "to_regclass" in plano:
            return [("fight_forecasts" if self.tabla else None,)]
        if "from fight_forecasts" in plano:
            return list(self.congeladas)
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


@pytest.fixture
def entorno(monkeypatch, tmp_path):
    """No .env anywhere and only the read-only URL in the environment."""
    monkeypatch.setattr(cp, "RAIZ", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL_OWNER", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgres://solo-lectura")
    return monkeypatch


def test_seco_por_defecto(entorno, fakedb, capsys):
    base = Base(fakedb)
    entorno.setattr(cp, "_connect", base.connect)
    codigo = cp.main(["casas", "--evento", "1105"])
    assert codigo == 0
    assert base.conexiones and all(ro for _dsn, ro in base.conexiones), base.conexiones
    assert base.escrituras() == []
    salida = capsys.readouterr().out
    assert "SIMULACION" in salida
    assert "21251" in salida


def test_aplicar_exige_owner(entorno, fakedb, capsys):
    base = Base(fakedb)
    entorno.setattr(cp, "_connect", base.connect)
    with pytest.raises(SystemExit) as fin:
        cp.main(["casas", "--evento", "1105", "--aplicar"])
    assert "DATABASE_URL_OWNER" in str(fin.value)
    assert base.conexiones == [], "abrio la base antes de comprobar la URL del dueno"


def test_aplicar_escribe_con_do_nothing(entorno, fakedb):
    entorno.setenv("DATABASE_URL_OWNER", "postgres://dueno")
    base = Base(fakedb)
    entorno.setattr(cp, "_connect", base.connect)
    assert cp.main(["casas", "--evento", "1105", "--aplicar"]) == 0
    assert ("postgres://dueno", False) in base.conexiones
    escritas = base.escrituras()
    assert len(escritas) == 1, escritas  # 22143 has no odds: not frozen
    assert "on conflict (fight_id, source) do nothing" in escritas[0].lower()
    escritora = [c for c, (_d, ro) in zip(base.conns, base.conexiones) if not ro][0]
    assert escritora.commits == 1


def test_no_sobrescribe(entorno, fakedb, capsys):
    entorno.setenv("DATABASE_URL_OWNER", "postgres://dueno")
    # Already frozen with other odds.
    base = Base(fakedb, congeladas=[(21251, "casas", 1807, 7007, 0.55) + RESTO])
    entorno.setattr(cp, "_connect", base.connect)
    assert cp.main(["casas", "--evento", "1105", "--aplicar"]) == 0
    assert base.escrituras() == []
    assert "distinto" in capsys.readouterr().out.lower()


def test_igual_no_se_reescribe(entorno, fakedb, capsys):
    entorno.setenv("DATABASE_URL_OWNER", "postgres://dueno")
    (fc,) = cp.freeze_casas(cp.fights_from_rows(FILAS_1105[:1]), "viernes")
    base = Base(fakedb, congeladas=[congelada(fc)])
    entorno.setattr(cp, "_connect", base.connect)
    assert cp.main(["casas", "--evento", "1105", "--aplicar"]) == 0
    assert base.escrituras() == []
    assert "igual" in capsys.readouterr().out.lower()


def test_reemplazar_actualiza(entorno, fakedb):
    entorno.setenv("DATABASE_URL_OWNER", "postgres://dueno")
    base = Base(fakedb, congeladas=[(21251, "casas", 1807, 7007, 0.55) + RESTO])
    entorno.setattr(cp, "_connect", base.connect)
    assert cp.main(["casas", "--evento", "1105", "--aplicar", "--reemplazar"]) == 0
    (escrita,) = base.escrituras()
    assert "do update set" in escrita.lower()


# --- 8b. --reemplazar corrige TODA la fila, no solo la p ----------------------
def _ours(reason="frase corregida", **kw):
    datos = dict(
        fight_id=21251,
        source="ours",
        red_fighter_id=1807,
        blue_fighter_id=7007,
        p_red=0.65,
        reason=reason,
        detail={},
        origin="viernes",
    )
    datos.update(kw)
    return cp.Forecast(**datos)


def _existente(fc, **cambios):
    fila = congelada(fc, **cambios)
    return {(fila[0], fila[1]): fila[2:]}


def test_reemplazar_corrige_la_frase_con_la_misma_p():
    nuevo = _ours("frase corregida")
    existente = _existente(nuevo, reason="frase con errata")
    escribir, notas = cp.plan_writes([nuevo], existente, True)
    assert escribir == [nuevo], notas
    assert "frase" in notas[0] and "DISTINTO" in notas[0], notas


def test_sin_reemplazar_la_frase_distinta_avisa_y_no_toca():
    nuevo = _ours("frase corregida")
    existente = _existente(nuevo, reason="frase con errata")
    escribir, notas = cp.plan_writes([nuevo], existente, False)
    assert escribir == []
    assert "DISTINTO" in notas[0] and "frase" in notas[0] and "--reemplazar" in notas[0]


@pytest.mark.parametrize(
    "columna, guardado, campo",
    [
        ("detail", {"methods": {"red": {"p": 0.6}}}, "detalle"),
        ("origin", "archivo:prediccion-1099", "origen"),
        ("red", 9999, "esquinas"),
    ],
)
def test_reemplazar_corrige_cualquier_columna(columna, guardado, campo):
    nuevo = _ours(detail={"methods": {"red": {"p": 0.65}}})
    escribir, notas = cp.plan_writes(
        [nuevo], _existente(nuevo, **{columna: guardado}), True
    )
    assert escribir == [nuevo], notas
    assert campo in notas[0], notas


def test_detalle_igual_aunque_cambie_el_orden_de_las_claves():
    nuevo = _ours(detail={"a": 1, "b": {"x": 0.5, "y": [1, 2]}})
    guardado = {"b": {"y": [1, 2], "x": 0.5}, "a": 1}
    escribir, notas = cp.plan_writes([nuevo], _existente(nuevo, detail=guardado), True)
    assert escribir == [] and "igual" in notas[0], notas


def test_detalle_guardado_como_texto_json_tambien_se_compara():
    nuevo = _ours(detail={"a": 1})
    escribir, _ = cp.plan_writes([nuevo], _existente(nuevo, detail='{"a": 1}'), True)
    assert escribir == []


def test_congelado_el_mismo_instante_en_otra_zona_es_igual():
    # 23:48 CET is 22:48 UTC: the same moment, not a change.
    nuevo = _ours(frozen_at="2026-10-29T23:48:00+01:00")
    guardado = datetime(2026, 10, 29, 22, 48, tzinfo=timezone.utc)
    escribir, notas = cp.plan_writes(
        [nuevo], _existente(nuevo, frozen_at=guardado), True
    )
    assert escribir == [] and "igual" in notas[0], notas


def test_reemplazar_corrige_la_hora_de_congelado():
    nuevo = _ours(frozen_at="2026-10-29T23:48:00+01:00")
    escribir, notas = cp.plan_writes(
        [nuevo], _existente(nuevo, frozen_at=CONGELADO_EL), True
    )
    assert escribir == [nuevo] and "congelado_el" in notas[0], notas


def test_sin_congelado_el_no_se_compara_la_hora():
    # Without --congelado-el the row would get NOW(): re-running must stay a no-op.
    nuevo = _ours(frozen_at=None)
    escribir, notas = cp.plan_writes([nuevo], _existente(nuevo), True)
    assert escribir == [] and "igual" in notas[0], notas


def test_reemplazar_la_frase_desde_main(entorno, fakedb, tmp_path):
    entorno.setenv("DATABASE_URL_OWNER", "postgres://dueno")
    desde = tmp_path / "nuestro.json"
    fila = {
        "fight_id": 21251,
        "red_fighter_id": 1807,
        "blue_fighter_id": 7007,
        "p_red": 0.65,
        "reason": "frase corregida",
    }
    desde.write_text(json.dumps({"fights": [fila]}), encoding="utf-8")
    viejo = _ours("frase con errata")
    base = Base(fakedb, congeladas=[congelada(viejo)])
    entorno.setattr(cp, "_connect", base.connect)
    orden = ["nuestro", "--evento", "1105", "--desde", str(desde), "--aplicar"]
    assert cp.main(orden + ["--reemplazar"]) == 0
    (escrita,) = base.escrituras()
    assert "do update set" in escrita.lower()


def test_aplicar_sin_la_035_aborta(entorno, fakedb, capsys):
    entorno.setenv("DATABASE_URL_OWNER", "postgres://dueno")
    base = Base(fakedb, tabla=False)
    entorno.setattr(cp, "_connect", base.connect)
    assert cp.main(["casas", "--evento", "1105", "--aplicar"]) == 1
    assert base.escrituras() == []
    assert "035" in capsys.readouterr().out


def test_no_congela_velada_empezada(entorno, fakedb, capsys):
    filas = [FILAS_1105[0][:7] + (1807, "KO/TKO", 1.6, 2.374), FILAS_1105[1]]
    base = Base(fakedb, filas=filas)
    entorno.setattr(cp, "_connect", base.connect)
    assert cp.main(["casas", "--evento", "1105"]) == 1
    assert "empez" in capsys.readouterr().out.lower()


# --- 9. La migracion ----------------------------------------------------------
def test_migracion_035_aditiva_y_legible_por_la_web():
    sql = MIGRACION_035.read_text(encoding="utf-8")
    plano = " ".join(line.split("--", 1)[0] for line in sql.splitlines())
    plano = " ".join(plano.split()).lower()
    assert plano.startswith("begin;") and plano.endswith("commit;")
    assert "set local lock_timeout" in plano
    assert "create table if not exists fight_forecasts" in plano
    assert "primary key (fight_id, source)" in plano
    assert "check (source in ('ours', 'model', 'casas'))" in plano
    assert "p_red >= 0 and p_red <= 1" in plano
    assert "grant select on table fight_forecasts to mma_app_readonly" in plano
    for peligrosa in (
        "drop table",
        "delete from",
        "update ",
        "truncate",
        "alter table fights",
    ):
        assert peligrosa not in plano, peligrosa


def test_la_035_nombra_los_scripts_que_deben_repuntarla():
    # The FKs have no ON DELETE on purpose: a fighter merge or a fight cleanup
    # with a frozen forecast fails until it repoints fight_forecasts. The
    # header names them so u-i6f (and whoever touches them) cannot miss it.
    cabecera = MIGRACION_035.read_text(encoding="utf-8").split("BEGIN;")[0]
    for script in (
        "fusionar_fichas.py",
        "merge_duplicate_fighters.py",
        "consolidate_fighters.py",
        "reconcile.py",
        "cleanup_orphan_fights.py",
        "clean_duplicate_fights.py",
    ):
        assert script in cabecera, script


def test_las_columnas_del_script_existen_en_la_035():
    sql = MIGRACION_035.read_text(encoding="utf-8").lower()
    for columna in cp.INSERT_COLUMNS:
        assert columna in sql, columna


def test_el_detalle_viaja_como_json():
    f = cp.Forecast(
        1, "model", 10, 20, 0.6, None, {"topFeatures": [{"value": 1.5}]}, "viernes"
    )
    sql, params = cp.build_insert(f, replace=False)
    assert json.loads(params[cp.INSERT_COLUMNS.index("detail")]) == {
        "topFeatures": [{"value": 1.5}]
    }
    assert sql.count("%s") == len(cp.INSERT_COLUMNS)


# --- 10. El archivo de las veladas pasadas ------------------------------------
def test_archivo_desde_medicion():
    medicion = {
        "event_id": 1099,
        "rows": [
            {
                "id": 17860,
                "red": "Renato Moicano",
                "blue": "Tom Nolan",
                "red_won": 0,
                "model": 0.384506711327698,
                "ours": 0.51,
                "ours_methods": {
                    "red": {"name": "Moicano", "p": 0.51},
                    "blue": {"name": "Nolan", "p": 0.49},
                },
                "bet365_odds": {"red": 1.83, "blue": 2.0},
                "bet365": 0.5221932114882506,
            }
        ],
    }
    modelo = {
        "redProbability": 0.384506711327698,
        "topFeatures": [{"name": "age_diff"}],
        "methodPrediction": {"predicted": "decision"},
        "lowConfidence": False,
        "modelTrainedAt": "2026-10-20",
        "context": {"anchor": "fight", "anchorFightId": 17860},
        "fighters": {"red": {"id": 6961}, "blue": {"id": 6665}},
    }
    pronos = cp.load_medicion(
        medicion, [("modelo_17860.json", modelo)], "archivo:prediccion-1099", "jueves"
    )
    por_fuente = {f.source: f for f in pronos}
    assert set(por_fuente) == {"ours", "model", "casas"}
    assert por_fuente["ours"].p_red == 0.51
    assert por_fuente["ours"].detail["methods"]["red"]["name"] == "Moicano"
    assert por_fuente["model"].detail["topFeatures"] == [{"name": "age_diff"}]
    assert por_fuente["casas"].detail["cuotas"] == {"red": 1.83, "blue": 2.0}
    assert por_fuente["casas"].detail["momento"] == "jueves"
    assert all((f.red_fighter_id, f.blue_fighter_id) == (6961, 6665) for f in pronos)
    assert all(f.origin == "archivo:prediccion-1099" for f in pronos)


def test_archivo_desde_medicion_sin_fichero_del_modelo_usa_los_nombres():
    medicion = {
        "rows": [
            {
                "id": 1,
                "red": "A Uno",
                "blue": "B Dos",
                "model": 0.4,
                "ours": 0.6,
                "bet365": 0.5,
            }
        ]
    }
    pronos = cp.load_medicion(medicion, [], "archivo:x", "jueves")
    assert all(f.red_fighter_id is None and f.red_name == "A Uno" for f in pronos)


PAGINA = """
<article class="bout" data-fight-id="18256"><h3>Drew Dober</h3><h3>Chris Duncan</h3>
<div class="pick"><span class="pick-name">Chris Duncan: lo más probable, a los puntos</span></div>
<dl class="notes"><div class="note"><dt>Cifras</dt><dd>Duncan 64&nbsp;%: decisión 28&nbsp;%, KO/TKO 20&nbsp;%,
sumisión 16&nbsp;%. Dober 36&nbsp;%: KO/TKO 29&nbsp;%, decisión 6&nbsp;%, sumisión 1&nbsp;%. Llega a los puntos: 34&nbsp;%.</dd></div></dl>
</article>
"""

CARD = {
    "event_id": 1096,
    "fights": [
        {
            "fight_id": 18256,
            "red": {"id": 6443, "name": "Drew Dober"},
            "blue": {"id": 6215, "name": "Chris Duncan"},
            "model": {
                "red": 0.3098,
                "blue": 0.6902,
                "lowConfidence": False,
                "topFeatures": [{"name": "x"}],
            },
        }
    ],
}

CUOTAS = {
    "fights": [
        {
            "fight_id": 18256,
            "red": "Drew Dober",
            "blue": "Chris Duncan",
            "bet365": [
                {
                    "market": "Ganador del combate",
                    "selection": "Drew Dober",
                    "odds": 2.5,
                },
                {
                    "market": "Ganador del combate",
                    "selection": "Chris Duncan",
                    "odds": 1.53,
                },
                {"market": "Total", "selection": "Más de 2.5", "odds": 2.0},
            ],
        }
    ]
}


def test_archivo_desde_la_pagina_publicada():
    modelo = {
        "redProbability": 0.30982,
        "methodPrediction": {"predicted": "decision"},
        "modelTrainedAt": "2026-10-20",
        "context": {"anchorFightId": 18256},
        "fighters": {"red": {"id": 6443}, "blue": {"id": 6215}},
    }
    pronos = cp.load_published(
        PAGINA,
        CARD,
        CUOTAS,
        [("modelo_18256.json", modelo)],
        None,
        "archivo:prediccion-1096",
        "viernes",
    )
    por_fuente = {f.source: f for f in pronos}
    assert por_fuente["ours"].p_red == pytest.approx(0.36)
    assert (
        por_fuente["ours"].detail["pick"]
        == "Chris Duncan: lo más probable, a los puntos"
    )
    assert por_fuente["model"].p_red == 0.30982  # full precision from the file
    assert por_fuente["model"].detail["methodPrediction"] == {"predicted": "decision"}
    assert por_fuente["casas"].p_red == pytest.approx(cp.devig(2.5, 1.53))
    assert por_fuente["casas"].detail["momento"] == "viernes"
    assert all((f.red_fighter_id, f.blue_fighter_id) == (6443, 6215) for f in pronos)


def test_archivo_publicado_descarta_un_fichero_del_modelo_que_no_cuadra():
    # Old pairing under the same id (1095: 18704 changed rival on 6-nov).
    otro = {
        "redProbability": 0.7,
        "context": {"anchorFightId": 18256},
        "fighters": {"red": {"id": 6443}, "blue": {"id": 1}},
    }
    pronos = cp.load_published(
        PAGINA,
        CARD,
        CUOTAS,
        [("modelo_18256.json", otro)],
        None,
        "archivo:x",
        "viernes",
    )
    modelo = next(f for f in pronos if f.source == "model")
    assert modelo.p_red == 0.3098 and "methodPrediction" not in modelo.detail


@pytest.mark.parametrize(
    "p, nivel",
    [(0.5591, "media"), (0.6449, "media"), (0.645, "alta"), (0.5549, "pareja")],
)
def test_nivel_sobre_el_porcentaje_entero(p, nivel):
    assert cp.level(p) == nivel


def test_archivo_publicado_anota_el_id_viejo_del_fichero_del_modelo():
    modelo = {
        "redProbability": 0.30982,
        "context": {"anchor": "fight", "anchorFightId": 18000},
        "fighters": {"red": {"id": 6443}, "blue": {"id": 6215}},
    }
    pronos = cp.load_published(
        PAGINA,
        CARD,
        CUOTAS,
        [("modelo_18000.json", modelo)],
        {"18000": 18256},
        "archivo:x",
        "viernes",
    )
    contexto = next(f for f in pronos if f.source == "model").detail["context"]
    assert contexto == {
        "anchor": "fight",
        "anchorFightId": 18256,
        "anchorFightIdAlGuardar": 18000,
    }
    assert modelo["context"]["anchorFightId"] == 18000, "no se toca el fichero leido"


# --- 11. La hora de congelado del archivo -------------------------------------
ARCHIVO_1099 = ["archivo", "--evento", "1099", "--medicion", "m.json"]
ARCHIVO_1099 += ["--momento", "jueves"]


def test_archivo_exige_congelado_el(capsys):
    # Without it every archive row would get NOW(): the load day, not the forecast's.
    with pytest.raises(SystemExit):
        cp.build_parser().parse_args(ARCHIVO_1099)
    assert "--congelado-el" in capsys.readouterr().err


def test_archivo_con_congelado_el_se_acepta():
    args = cp.build_parser().parse_args(
        ARCHIVO_1099 + ["--congelado-el", "2026-10-29T23:48:00+01:00"]
    )
    assert args.congelado_el == "2026-10-29T23:48:00+01:00"


@pytest.mark.parametrize("valor", ["2026-10-29T23:48:00", "29-oct a las 23:48"])
def test_congelado_el_sin_zona_horaria_se_rechaza(valor, capsys):
    # A naive hour would be read in the session's time zone: one more hour of doubt.
    with pytest.raises(SystemExit):
        cp.build_parser().parse_args(ARCHIVO_1099 + ["--congelado-el", valor])
    assert "zona" in capsys.readouterr().err


@pytest.mark.parametrize("orden", ["modelo", "casas"])
def test_el_flujo_del_viernes_sigue_sin_congelado_el(orden):
    assert (
        cp.build_parser().parse_args([orden, "--evento", "1105"]).congelado_el is None
    )


def test_el_docstring_da_la_hora_de_cada_velada_del_archivo():
    # End of that day's odds capture (odds.json, captured_at_local).
    for evento, hora in {
        1089: "2026-10-16T22:53:00+02:00",
        1093: "2026-10-22T22:32:00+02:00",
        1095: "2026-11-06T21:46:00+01:00",
        1096: "2026-11-13T21:58:00+01:00",
        1099: "2026-10-29T23:48:00+01:00",
    }.items():
        linea = [
            ln for ln in cp.__doc__.splitlines() if ln.strip().startswith(str(evento))
        ]
        assert any(hora in ln for ln in linea), (evento, hora)
