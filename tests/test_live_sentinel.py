"""El centinela del directo: quien decide a que hora hay que despertar.

EL PROBLEMA QUE RESUELVE: de los 8 eventos futuros con hora, los crons del repo
solo cubren los que caen en sus dos ventanas de sabado. El 1063 (1-ago) y el
1087 (8-ago) no los cubre nada, y esta medido que el scheduler de GitHub da
~1 run/hora pidas lo que pidas (peor caso observado: 3h33 de retraso). Un cron
de un solo uso no es opcion; los workflow_dispatch arrancan al instante.

TRES TRAMPAS QUE ESTE MODULO EXISTE PARA NO PISAR, las tres medidas contra la BD
real el 26-jul-2026:

1. `start_time` NO es el principio de la velada. 7 de los 8 eventos futuros
   tienen `prelims_time` NULL, y anclar en `start_time` habria perdido las 3 h
   de prelims del 25-jul.

2. `event_date` MIENTE hasta en 24 h. El 1087 tiene event_date sabado 8-ago y
   start_time domingo 9-ago 00:00Z. Aqui se razona SIEMPRE en hora UTC absoluta.

3. La duracion NO se fija, se calcula desde la hora real de arranque. El 25-jul
   el plan decia 185 min (pensado para las 12:45), se lanzo a las 11:46 y hubo
   que recalcular a 244 para que el relevo cayera igual en el hueco muerto. Con
   185 el job A habria muerto EN MITAD de los prelims.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from scripts import live_sentinel
from scripts.live_sentinel import (
    EVENTOS_SQL,
    MINUTOS_DE_GRACIA_TRAS_EL_ESTELAR,
    ancla_de_evento,
    hay_algo_que_grabar,
    plan_de_arranque,
)

UTC = timezone.utc


def _t(iso: str) -> datetime:
    return datetime.fromisoformat(iso).replace(tzinfo=UTC)


# --------------------------------------------------------------- el ancla


def test_ancla_prefiere_las_prelims_tempranas():
    assert ancla_de_evento(
        early_prelims_time=_t("2026-07-25T12:00"),
        prelims_time=_t("2026-07-25T13:00"),
        start_time=_t("2026-07-25T16:00"),
    ) == _t("2026-07-25T12:00")


def test_ancla_cae_a_las_prelims_normales():
    # El caso del 1063 (1-ago): prelims 14:00Z, estelar 17:00Z.
    assert ancla_de_evento(None, _t("2026-08-01T14:00"), _t("2026-08-01T17:00")) == _t(
        "2026-08-01T14:00"
    )


def test_ancla_sin_prelims_resta_cuatro_horas():
    # 7 de los 8 eventos futuros estan asi. El 1087: estelar 9-ago 00:00Z.
    assert ancla_de_evento(None, None, _t("2026-08-09T00:00")) == _t("2026-08-08T20:00")


def test_ancla_sin_ninguna_hora_no_existe():
    assert ancla_de_evento(None, None, None) is None


# ------------------------------------------------- a quien se despierta y cuando


def test_evento_lejano_no_despierta_a_nadie():
    # A 6 dias vista no hay nada que hacer: el run sale verde en segundos, que
    # es el 95 % de las ejecuciones.
    plan = plan_de_arranque(
        ancla=_t("2026-08-01T14:00"),
        start_time=_t("2026-08-01T17:00"),
        ahora=_t("2026-07-26T13:00"),
        lookahead_horas=5,
    )
    assert plan is None


def test_evento_dentro_de_la_ventana_duerme_hasta_t_menos_15():
    plan = plan_de_arranque(
        ancla=_t("2026-08-01T14:00"),
        start_time=_t("2026-08-01T17:00"),
        ahora=_t("2026-08-01T11:00"),
        lookahead_horas=5,
    )
    assert plan is not None
    # Arranca a las 13:45Z, o sea duerme 2 h 45 min.
    assert plan.arranque == _t("2026-08-01T13:45")
    assert plan.dormir_segundos == 165 * 60


def test_el_relevo_cae_ANTES_del_estelar_no_en_mitad():
    """La leccion cara del 25-jul, convertida en test.

    Con el 1063: arranque 13:45Z y estelar a las 17:00Z. Si A durase los 235 min
    por defecto moriria a las 17:40Z, o sea EN MITAD del combate estelar, que es
    exactamente lo que se quiso evitar. Tiene que morir justo antes de que
    empiece, para que el fallo (si lo hay) se vea con la velada aun por delante.
    """
    plan = plan_de_arranque(
        ancla=_t("2026-08-01T14:00"),
        start_time=_t("2026-08-01T17:00"),
        ahora=_t("2026-08-01T11:00"),
        lookahead_horas=5,
    )
    fin_de_a = plan.arranque + timedelta(minutes=plan.minutos_a)
    assert fin_de_a <= _t("2026-08-01T17:00"), "A no puede morir dentro del estelar"
    assert fin_de_a >= _t("2026-08-01T16:30"), "ni tan pronto que deje un hueco largo"


def test_la_duracion_se_calcula_desde_el_arranque_real():
    # Mismo evento, pero el centinela llega tarde y arranca ya empezadas las
    # prelims: la duracion de A tiene que ENCOGER, no mantenerse.
    pronto = plan_de_arranque(
        ancla=_t("2026-08-01T14:00"), start_time=_t("2026-08-01T17:00"),
        ahora=_t("2026-08-01T11:00"), lookahead_horas=5,
    )
    tarde = plan_de_arranque(
        ancla=_t("2026-08-01T14:00"), start_time=_t("2026-08-01T17:00"),
        ahora=_t("2026-08-01T15:30"), lookahead_horas=5,
    )
    assert tarde is not None
    assert tarde.minutos_a < pronto.minutos_a


def test_si_el_ancla_ya_paso_se_dispara_YA_sin_dormir():
    # Nunca dormir un numero negativo de segundos.
    plan = plan_de_arranque(
        ancla=_t("2026-08-01T14:00"),
        start_time=_t("2026-08-01T17:00"),
        ahora=_t("2026-08-01T15:00"),
        lookahead_horas=5,
    )
    assert plan is not None
    assert plan.dormir_segundos == 0


def test_no_se_despierta_por_una_velada_ya_terminada():
    # 5 h despues del estelar la velada esta muerta: no tiene sentido grabar.
    plan = plan_de_arranque(
        ancla=_t("2026-08-01T14:00"),
        start_time=_t("2026-08-01T17:00"),
        ahora=_t("2026-08-01T22:00"),
        lookahead_horas=5,
    )
    assert plan is None


def test_el_sueno_nunca_agota_el_tope_de_360_minutos_del_job():
    """Tope DURO de GitHub: un job muere a los 360 min. Si el centinela durmiera
    mas de la cuenta, moriria antes de disparar y la velada se perderia sin que
    nadie lo notara — el peor fallo posible, porque sale en verde.
    """
    plan = plan_de_arranque(
        ancla=_t("2026-08-09T00:00"),
        start_time=_t("2026-08-09T04:00"),
        ahora=_t("2026-08-08T19:00"),
        lookahead_horas=6,
    )
    assert plan is not None
    margen = plan.dormir_segundos / 60 + plan.minutos_a
    assert plan.dormir_segundos / 60 <= 300, "el sueno solo, ya se pasaria del tope"
    assert margen  # el job del bucle es OTRO run: aqui solo importa el sueno


def test_el_1087_no_se_planifica_por_event_date():
    """El 1087 tiene event_date sabado 8-ago y start_time domingo 9-ago 00:00Z.

    Quien planifique por la fecha se equivoca en 20 h y lanza el bucle sobre un
    scoreboard vacio, que ademas rompe el guard de la primera pasada y termina
    en verde en segundos.
    """
    ancla = ancla_de_evento(None, None, _t("2026-08-09T00:00"))
    plan = plan_de_arranque(
        ancla=ancla, start_time=_t("2026-08-09T00:00"),
        ahora=_t("2026-08-08T17:00"), lookahead_horas=5,
    )
    assert plan is not None
    assert plan.arranque == _t("2026-08-08T19:45")


# ------------------ el centinela cada hora en punto, con reloj simulado (sola-2)
#
# Desde el 14-dic-2026 lo lanza el despertador en el minuto 0 de cada hora. La
# velada es la 1104: estelar el 17-ene-2027 a las 01:00Z y sin prelims en la base.

ESTELAR_1104 = _t("2027-01-17T01:00")


def _centinela(ahora: str, prelims: datetime | None = None):
    return plan_de_arranque(
        ancla=ancla_de_evento(None, prelims, ESTELAR_1104),
        start_time=ESTELAR_1104,
        ahora=_t(ahora),
        lookahead_horas=5,
    )


@pytest.mark.parametrize("hora", [16, 17, 18, 19, 20])
def test_1104_sin_prelims_arranca_a_las_2045(hora):
    plan = _centinela(f"2027-01-16T{hora}:00")
    assert plan is not None
    assert plan.arranque == _t("2027-01-16T20:45")
    assert plan.minutos_a + plan.minutos_b == 480  # hasta las 04:45Z


@pytest.mark.parametrize("hora", [17, 18, 19, 20, 21])
def test_1104_prelims_22Z_arranca_a_las_2145(hora):
    plan = _centinela(f"2027-01-16T{hora}:00", prelims=_t("2027-01-16T22:00"))
    assert plan is not None
    assert plan.arranque == _t("2027-01-16T21:45")
    assert plan.minutos_a + plan.minutos_b == 420  # el mismo final


def test_1104_a_las_15Z_nadie_duerme():
    """Seis horas antes sale en verde: ningun centinela duerme de mas."""
    assert _centinela("2027-01-16T15:00") is None
    assert _centinela("2027-01-12T20:00") is None


class _Base:
    """Una conexion de mentira que devuelve una sola velada."""

    def __init__(self, fila):
        self.fila, self.consulta = fila, ""

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, *_):
        self.consulta = sql

    def fetchall(self):
        return [self.fila]

    def set_session(self, **_):
        pass

    def close(self):
        pass


def _centinela_con_base(monkeypatch, ahora, *, estelar, activos, resueltos):
    """`_proximo_evento` entero, con su SQL y su filtro de combates."""

    class Reloj(datetime):
        @classmethod
        def now(cls, tz=None):
            return ahora

    base = _Base((1104, "UFC", None, None, estelar, activos, resueltos))
    monkeypatch.setattr(live_sentinel, "datetime", Reloj)
    monkeypatch.setattr(live_sentinel.psycopg2, "connect", lambda _dsn: base)
    encontrado = live_sentinel._proximo_evento("dsn", 5)
    # El limite tambien esta en el SQL: si fuese mas corto, la base no
    # devolveria la velada aunque Python la quisiera.
    assert f"'{MINUTOS_DE_GRACIA_TRAS_EL_ESTELAR} minutes'" in base.consulta
    return encontrado[1] if encontrado else None


# A y B acaban 3 h 45 despues del estelar. 12 s es lo que tarda el job en leer el
# plan, medido el 12-dic.


def test_1104_05Z_domingo_todo_resuelto_no_relanza(monkeypatch):
    assert _centinela_con_base(
        monkeypatch, _t("2027-01-17T05:00:12"),
        estelar=ESTELAR_1104, activos=13, resueltos=13,
    ) is None


def test_1104_05Z_domingo_con_un_combate_pendiente_relanza(monkeypatch):
    plan = _centinela_con_base(
        monkeypatch, _t("2027-01-17T05:00:12"),
        estelar=ESTELAR_1104, activos=13, resueltos=12,
    )
    assert plan is not None
    assert plan.dormir_segundos == 0


def test_ufc_334_el_disparo_de_las_06Z_relanza(monkeypatch):
    """EL CASO REAL del 14-nov-2026: estelar 02:00Z, ultima pasada del bucle a las
    05:47Z y un combate aun sin resultado."""
    assert _centinela_con_base(
        monkeypatch, _t("2026-11-15T06:00:12"),
        estelar=_t("2026-11-15T02:00"), activos=13, resueltos=12,
    ) is not None


@pytest.mark.parametrize("minuto", range(0, 60, 5))
def test_una_velada_larga_se_relanza_una_vez_y_no_toda_la_noche(monkeypatch, minuto):
    """Sea cual sea el minuto del estelar, tras morir B hay UN disparo en punto
    que relanza, y lo relanzado acaba antes de 7 h. B muere a las 3 h 45 y pico:
    el 14-nov la ultima pasada fue a las 3 h 47."""
    estelar = ESTELAR_1104 + timedelta(minutes=minuto)
    vivo_hasta = estelar + timedelta(hours=3, minutes=50)
    planes = []
    for hora in range(4, 16):
        ahora = _t(f"2027-01-17T{hora:02d}:00:56")
        if ahora <= vivo_hasta:
            continue  # hay un bucle vivo: lo para el recuento, no el plan
        plan = _centinela_con_base(
            monkeypatch, ahora, estelar=estelar, activos=13, resueltos=12,
        )
        if plan is not None:
            planes.append(plan)
            vivo_hasta = ahora + timedelta(minutes=plan.minutos_a + plan.minutos_b)
    assert len(planes) == 1
    assert vivo_hasta <= estelar + timedelta(hours=7)


def test_el_vigilante_mira_hasta_mas_tarde_que_el_centinela():
    """Es la ultima red: si el limite del centinela lo pasara, un relanzamiento
    que fallase no lo veria nadie."""
    from scripts.live_watchdog import HORAS_TRAS_EL_ESTELAR

    assert HORAS_TRAS_EL_ESTELAR * 60 > MINUTOS_DE_GRACIA_TRAS_EL_ESTELAR


# ------------------------------------------- la velada que YA se ha peleado


def test_una_velada_con_todos_los_resultados_no_se_graba():
    """EL FALLO DEL 1-AGO-2026, cazado en caliente a las 20:36Z.

    El 1063 termino a las ~19:40Z y seguia en status 'upcoming' (el flip a
    'completed' lo hace refresh-upcoming al dia siguiente, y con razon: guarda
    en `event_date < CURRENT_DATE` para no cerrar un evento que aun no ha
    ocurrido). Como el guard de gracia miraba `start_time + 4 h` = 21:00Z, el
    centinela daba la velada por viva y planeaba arrancar el bucle con
    `dormir_segundos = 0`: cuatro workflows disparados sobre una velada
    terminada, escribiendo sobre resultados ya cerrados.

    La hora no basta para saber si una velada sigue viva. El dato, si.
    """
    assert hay_algo_que_grabar(combates_activos=14, combates_resueltos=14) is False


def test_alargar_la_gracia_no_revive_el_fallo_del_1_ago(monkeypatch):
    """El mismo caso, a su hora, con la gracia de hoy (que es mas larga)."""
    for hora in ("20:36", "21:00", "21:40"):
        assert _centinela_con_base(
            monkeypatch, _t(f"2026-08-01T{hora}"),
            estelar=_t("2026-08-01T17:00"), activos=14, resueltos=14,
        ) is None


def test_una_velada_a_medias_si_se_graba():
    """El caso normal a mitad de velada: han caido los prelims y falta el
    estelar. Es EXACTAMENTE cuando mas falta hace el bucle."""
    assert hay_algo_que_grabar(combates_activos=14, combates_resueltos=8) is True


def test_una_cartelera_sin_empezar_se_graba():
    assert hay_algo_que_grabar(combates_activos=14, combates_resueltos=0) is True


def test_una_cartelera_vacia_se_graba_igual():
    """Sin combates cargados aun no se puede concluir que la velada acabo: seria
    dar por muerta una cartelera que el scraper todavia no ha traido. Ante la
    duda, grabar — el bucle sale en verde en segundos si no hay nada."""
    assert hay_algo_que_grabar(combates_activos=0, combates_resueltos=0) is True


def test_un_no_contest_no_deja_la_velada_viva_para_siempre():
    """UN EMPATE Y UN NO CONTEST NO TIENEN GANADOR, Y NO SE LO VA A DAR NADIE.

    Exigir `winner_id` para dar la velada por acabada es el mismo error que este
    guard vino a arreglar, en el otro sentido: la hora decia que seguia viva y
    aqui el DATO tambien lo diria, para siempre. Caso real: UFC 321
    (Aspinall-Gane), 13 combates, 12 con ganador y uno anulado (method 'CNC').
    """
    assert hay_algo_que_grabar(combates_activos=13, combates_resueltos=13) is False


# ------------------------------------ sobre QUE velada se despierta el centinela


def test_el_centinela_no_puede_disparar_sobre_un_road_to_ufc():
    """EL FALLO DEL 26-AGO-2026, por el lado que mas caro sale.

    La consulta pedia los proximos 'upcoming' por hora y nada mas, y el "Road To
    UFC" del viernes 28 (id 1094, 2 combates que ESPN ni siquiera lista) iba
    ANTES que la velada del sabado (id 1065, 13 combates). Y `_proximo_evento`
    devuelve la PRIMERA fila que le da un plan, no todas: el viernes el
    centinela habria disparado 285 + 235 min de bucle sobre una cartelera que el
    scraper no ve, con el vigilante gritando por las muestras que no llegan.

    El filtro es la columna generada `events.tier` de la migracion 028.
    """
    assert "tier NOT IN" in EVENTOS_SQL


def test_la_plantilla_de_porcentaje_sigue_entera():
    """LA TRAMPA DEL %, y es de las que revientan en produccion y no en la suite.

    Al meter el predicado, EVENTOS_SQL dejo de ser un string normal y paso a ser
    un f-string — pero SIGUE usandose como plantilla de `%`:
    `EVENTOS_SQL % MINUTOS_DE_GRACIA_TRAS_EL_ESTELAR` en `_proximo_evento`. Los dos
    mecanismos conviven mientras nadie meta un `%` literal en lo que se
    interpola; en cuanto alguien lo haga, el `%` de aqui abajo lanza ValueError
    y el centinela muere ANTES de mirar si hay velada. Un `%s` de mas tampoco
    perdona: `not enough arguments for format string`.

    Que el test consiga formatear ya es media prueba. Lo demas es comprobar que
    el hueco se ha rellenado de verdad y que no ha quedado ninguno suelto.
    """
    sql = EVENTOS_SQL % MINUTOS_DE_GRACIA_TRAS_EL_ESTELAR

    assert "%s" not in sql, "ha quedado un hueco de plantilla sin rellenar"
    assert "%" not in sql, f"queda un % suelto en la consulta:\n{sql}"
    assert f"interval '{MINUTOS_DE_GRACIA_TRAS_EL_ESTELAR} minutes'" in sql
    # Y el predicado tiene que sobrevivir al formateo, no solo estar en la
    # plantilla: si alguien lo escribiera con un `%` dentro, aqui se veria.
    assert "tier NOT IN" in sql

