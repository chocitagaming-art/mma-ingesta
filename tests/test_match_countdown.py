# -*- coding: utf-8 -*-
"""El Countdown de cada velada (migracion 038): guarda, escritura y cron.

QUE SE FIJA AQUI. `src/scrapers/match_countdown.py` busca en el canal oficial
de la UFC el «UFC <N> Countdown - Full Episode» de cada velada proxima y lo
escribe en events.countdown_video_id (+ _title), FIRST-WRITER-WINS:

  1. acepta el Countdown real del UFC 335 (evento 1097) publicado el 6-dic;
  2. entre el episodio completo y sus piezas («Countdown - Oliveira vs Lopes»,
     publicadas EL MISMO DIA y por delante en la lista), gana el completo, y
     con solo piezas no se escribe nada: una pieza ocuparia la columna y el
     completo ya no podria entrar nunca;
  3. rechaza el Countdown de otro numero, el hashtag pegado («#ufc335»), un
     short, uno fuera de la ventana [velada - 9 d, velada - 3 d], trailers y
     el boxeo que sube el mismo canal;
  4. no pisa un Countdown ya puesto, y un video no va a dos veladas, ni
     siquiera dias despues, cuando una de las dos ya no es objetivo;
  5. sin objetivos no se gasta ni una unidad de cuota.

REVISION DE CODEX (11-dic), y lo que se fija por ella:
  - el automatico solo rellena NUMERADAS: las Fight Nights se saltan y el log
    dice que van a mano (los dos casos de Codex: APEX a una semana y el mismo
    dia);
  - el numero principal exige separador, pero un «UFC336» pegado VETA;
  - duracion VERIFICADA obligatoria y minimo propio de 10 minutos;
  - un UniqueViolation (indice de la 039) salta esa velada sin tumbar la pasada;
  - sin ventana abierta (o sin clave) ni una llamada a YouTube, y duraciones
    solo de los Full Episode que casan con alguna velada;
  - su propio workflow, refresh-countdown.yml.

LOS DATOS REALES salen de una medicion del 11-dic-2026 sobre las ~4.000
ultimas subidas del canal (playlistItems + videos.list): los 23 titulos con
"countdown" de ene a dic-2026, con su fecha y su duracion.

NI RED NI POSTGRES: feeds, duraciones y conexion se inyectan o se falsean.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg2
import pytest
import yaml

from src.scrapers import match_countdown as mc
from src.scrapers import ufc_numbers
from src.scrapers.match_faceoffs import FeedVideo, TargetEvent
from src.scrapers.repositories.events import set_event_countdown_video

RAIZ = Path(__file__).resolve().parents[1]

# --- El caso de hoy: UFC 335 (evento 1097) --------------------------------
COUNTDOWN = "pNMSq3ligSo"
COUNTDOWN_TITULO = "UFC 335 Countdown - Full Episode"
COUNTDOWN_SEGUNDOS = 39 * 60 + 39
PUBLICADO = date(2026, 12, 6)

EVENTO_1097 = TargetEvent(
    1097,
    "UFC 335: Oliveira vs. Lopes",
    "T-Mobile Arena, Las Vegas, NV, United States",
    date(2026, 12, 12),
)


def _video(titulo, dia=PUBLICADO, video_id=COUNTDOWN):
    return FeedVideo(video_id, titulo, dia)


def _largo(*videos, segundos=2400):
    """Duraciones VERIFICADAS de un episodio completo (40 min): sin ellas el
    automatico no escribe, asi que un test de la guarda que no las pase
    saldria verde por el motivo equivocado."""
    return {v.video_id: segundos for v in videos}


# Las 23 subidas reales con "countdown" en el titulo (11-dic-2026), en el
# orden en que las da la lista de subidas: la mas nueva primero.
#   (id, titulo, publicado, segundos)
_D = date
SUBIDAS_REALES = [
    ("C1DAnT-LXtE", "UFC 335 Countdown - Pereira vs Pavlovich", _D(2026, 12, 6), 1029),
    ("yoDYHVOqOCI", "UFC 335 Countdown - Oliveira vs Lopes", _D(2026, 12, 6), 1352),
    ("pNMSq3ligSo", "UFC 335 Countdown - Full Episode", _D(2026, 12, 6), 2379),
    (
        "46uAKr3WqY4",
        "Polymarket UFC 334 Countdown - Harrison vs Nunes",
        _D(2026, 11, 8),
        1274,
    ),
    ("b2bL25Zsg8o", "UFC 333 Countdown - Yan vs Dvalishvili 3", _D(2026, 10, 18), 865),
    ("EV6vnVemKLE", "UFC 333 Countdown - Volkanovski vs Evloev", _D(2026, 10, 18), 888),
    ("wmboSndrvzc", "UFC 333 Countdown - Full Episode", _D(2026, 10, 18), 1750),
    ("2v1rKTFJ8_0", "UFC 332 Countdown - Full Episode", _D(2026, 9, 27), 1421),
    (
        "x1YVBfP4TTs",
        "Crypto.com UFC 331 Countdown - Full Episode",
        _D(2026, 9, 13),
        1449,
    ),
    ("tKdjhOy7I3Q", "UFC 330 Countdown - Dern vs Robertson", _D(2026, 8, 9), 1187),
    ("cRl0W_0A9kk", "UFC 330 Countdown - Makhachev vs Garry", _D(2026, 8, 9), 1736),
    ("yf68hxsSDrg", "UFC 330 Countdown - Full Episode", _D(2026, 8, 9), 2922),
    (
        "WMolaYcYIhI",
        "ONE WEEK! Watch Countdown now! #ufcwhitehouse",
        _D(2026, 6, 7),
        61,
    ),
    ("HM69A6RWYe4", "UFC 328 Countdown - Van vs Taira", _D(2026, 5, 3), 1368),
    ("2PrTlyVFZXY", "UFC 328 Countdown - Chimaev vs Strickland", _D(2026, 5, 3), 1495),
    ("dLqEzeWaYMU", "UFC 328 Countdown - Full Episode", _D(2026, 5, 3), 2862),
    ("OSqjo_FrNQM", "UFC 327 Countdown - Full Episode", _D(2026, 4, 5), 1418),
    (
        "M-RwO7_6MhU",
        "UFC 326 카운트다운 | 할로웨이 vs 올리베이라 2#UFC #UFC326 #UFCCountdown",
        _D(2026, 3, 2),
        2166,
    ),
    ("1rhA2WVNWHM", "UFC 326 Countdown - Full Episode", _D(2026, 3, 1), 2166),
    (
        "yKdGcFags8w",
        "UFC 325 카운트다운 | 볼카노프키 vs 로페즈 2 #UFC #UFC325 #UFCCountdown",
        _D(2026, 1, 27),
        1873,
    ),
    ("rzgCYINFnuk", "UFC 325 Countdown - Hooker vs Saint-Denis", _D(2026, 1, 25), 984),
    (
        "VtugASXQ7jI",
        "UFC 325 Countdown - Volkanovski vs Lopes 2",
        _D(2026, 1, 25),
        1873,
    ),
    ("HEEUkNlYAis", "UFC 325 Countdown - Full Episode", _D(2026, 1, 25), 2861),
]
FEED_REAL = [FeedVideo(i, t, d) for i, t, d, _s in SUBIDAS_REALES]
DURACIONES_REALES = {i: s for i, _t, _d, s in SUBIDAS_REALES}

# Las numeradas de la base en ese tramo (nombre y fecha reales). La ubicacion
# no hace falta: una numerada se guarda SOLO por su numero.
NUMERADAS = [
    (1067, "UFC 325: Volkanovski vs. Lopes 2", date(2026, 1, 31), "HEEUkNlYAis"),
    (1071, "UFC 326: Holloway vs. Oliveira 2", date(2026, 3, 7), "1rhA2WVNWHM"),
    (1076, "UFC 327: Prochazka vs. Ulberg", date(2026, 4, 11), "OSqjo_FrNQM"),
    (1080, "UFC 328: Chimaev vs. Strickland", date(2026, 5, 9), "dLqEzeWaYMU"),
    # El 329 (Casa Blanca) no tiene Full Episode en el canal: solo un short.
    (1060, "UFC 329: McGregor vs. Holloway 2", date(2026, 7, 11), None),
    (1064, "UFC 330: Makhachev vs. Machado Garry", date(2026, 8, 15), "yf68hxsSDrg"),
    (1090, "Crypto.com UFC 331: Van vs. Pantoja 2", date(2026, 9, 19), "x1YVBfP4TTs"),
    (1092, "UFC 332: Silva vs. Wang", date(2026, 10, 3), "2v1rKTFJ8_0"),
    (1093, "UFC 333: Volkanovski vs. Evloev", date(2026, 10, 24), "wmboSndrvzc"),
    # El 334 solo tiene una PIEZA («Harrison vs Nunes»): se queda a NULL.
    (1096, "Polymarket UFC 334: Gane vs. Hokit", date(2026, 11, 14), None),
    (1097, "UFC 335: Oliveira vs. Lopes", date(2026, 12, 12), "pNMSq3ligSo"),
]


# --- 1. La guarda -----------------------------------------------------------


def test_acepta_el_countdown_real_del_ufc_335():
    elegido = mc.match_countdown(
        EVENTO_1097,
        [_video(COUNTDOWN_TITULO)],
        {COUNTDOWN: COUNTDOWN_SEGUNDOS},
    )

    assert elegido is not None
    assert elegido.video_id == COUNTDOWN
    assert elegido.title == COUNTDOWN_TITULO, "el titulo viaja con el id"


def test_sin_duracion_verificada_no_se_elige():
    """Revision de Codex (11-dic): la escritura automatica EXIGE la duracion
    verificada. Sin clave (None) o con el id sin duracion ({}), nada: una vez
    escrito, un video malo bloquea al bueno (first-writer-wins)."""
    video = _video(COUNTDOWN_TITULO)
    assert mc.match_countdown(EVENTO_1097, [video], None) is None
    assert mc.match_countdown(EVENTO_1097, [video], {}) is None
    assert mc.match_countdown(EVENTO_1097, [video], {"otroId00001": 2400}) is None


def test_entre_el_episodio_y_sus_piezas_gana_el_episodio_completo():
    """En la lista real las dos piezas van POR DELANTE del completo."""
    elegido = mc.match_countdown(EVENTO_1097, FEED_REAL, DURACIONES_REALES)
    assert elegido is not None
    assert elegido.video_id == COUNTDOWN


def test_solo_con_piezas_no_se_escribe_nada():
    """Una pieza ocuparia la columna (first-writer-wins) y el completo ya no
    podria entrar. Mejor NULL: lo fija el operador o la pasada siguiente."""
    piezas = [v for v in FEED_REAL if v.video_id in {"C1DAnT-LXtE", "yoDYHVOqOCI"}]
    assert mc.match_countdown(EVENTO_1097, piezas, DURACIONES_REALES) is None


@pytest.mark.parametrize(
    "titulo",
    [
        "UFC 336 Countdown - Full Episode",
        "UFC 334 Countdown - Full Episode",
        "UFC 3355 Countdown - Full Episode",
    ],
)
def test_rechaza_el_countdown_de_otro_numero(titulo):
    video = _video(titulo, video_id="otroNumero1")
    assert mc.match_countdown(EVENTO_1097, [video], _largo(video)) is None


@pytest.mark.parametrize(
    "titulo",
    [
        "#ufc335 countdown - Full Episode",
        "#UFC335 Countdown Full Episode",
        "UFC335 Countdown - Full Episode",
    ],
)
def test_rechaza_el_numero_pegado_o_con_almohadilla(titulo):
    """La grieta del hashtag del 1090: el numero va con separador real."""
    video = _video(titulo, video_id="hashtag0001")
    assert mc.match_countdown(EVENTO_1097, [video], _largo(video)) is None


@pytest.mark.parametrize(
    "titulo",
    [
        "UFC 335 Countdown - Full Episode | UFC336",
        "UFC 335 Countdown - Full Episode (UFC336)",
        "UFC336 / UFC 335 Countdown - Full Episode",
    ],
)
def test_un_numero_pegado_de_otra_velada_veta_a_la_numerada(titulo):
    """Revision de Codex (11-dic): el numero PRINCIPAL exige separador, pero
    un «UFC336» pegado tambien es otra velada y VETA."""
    video = _video(titulo, video_id="pegado00001")
    assert mc.match_countdown(EVENTO_1097, [video], _largo(video)) is None


def test_un_short_de_90_segundos_no_es_un_episodio_completo():
    """Revision de Codex (11-dic): con el umbral heredado del careo (75 s)
    pasaba un video de 90 s, y una vez escrito el bueno ya no entra."""
    video = _video(COUNTDOWN_TITULO)
    assert mc.match_countdown(EVENTO_1097, [video], {COUNTDOWN: 90}) is None
    short = _video(COUNTDOWN_TITULO, video_id="shortCd0040")
    assert mc.match_countdown(EVENTO_1097, [short], {"shortCd0040": 40}) is None


def test_el_umbral_propio_del_countdown_es_de_10_minutos_e_inclusivo():
    """Medido: el Full Episode mas corto dura 23 min (1.421 s, el UFC 332)."""
    assert mc.COUNTDOWN_MIN_DURATION_SECONDS == 600
    assert mc.COUNTDOWN_MIN_DURATION_SECONDS * 2 < min(
        s for i, t, _d, s in SUBIDAS_REALES if "Full Episode" in t
    )
    video = _video(COUNTDOWN_TITULO)
    assert mc.match_countdown(EVENTO_1097, [video], {COUNTDOWN: 600}) is not None
    assert mc.match_countdown(EVENTO_1097, [video], {COUNTDOWN: 599}) is None


def test_rechaza_uno_publicado_20_dias_antes():
    viejo = _video(COUNTDOWN_TITULO, dia=date(2026, 11, 22))
    assert mc.match_countdown(EVENTO_1097, [viejo], _largo(viejo)) is None


@pytest.mark.parametrize(
    "delta, casa",
    [
        (-10, False),
        (-9, True),
        (-6, True),
        (-3, True),
        (-2, False),
        (0, False),
        (1, False),
    ],
)
def test_la_ventana_es_de_9_a_3_dias_antes(delta, casa):
    """Medido: 6 dias antes en 9 de 9. La ventana dura 7 dias y no mas, para
    que dos veladas a una semana (el APEX, sabado tras sabado) no se toquen:
    con [-14, +1] el Countdown de una caia tambien en la de la otra."""
    video = _video(COUNTDOWN_TITULO, dia=EVENTO_1097.event_date + timedelta(days=delta))
    elegido = mc.match_countdown(EVENTO_1097, [video], _largo(video))
    assert (elegido is not None) is casa


def test_las_ventanas_de_dos_veladas_a_una_semana_no_se_tocan():
    antes = mc._DAYS_BEFORE
    despues = mc._DAYS_BEFORE_MIN
    assert antes - despues + 1 <= 7, "ventana de mas de 7 dias: se solapan"
    assert antes >= 6 >= despues, "la medicion (6 dias antes) debe quedar dentro"


@pytest.mark.parametrize(
    "titulo",
    [
        "UFC 335 Countdown - Full Episode Trailer",
        "UFC 335 Countdown Full Episode | Official Teaser",
        "UFC 335 Countdown - Full Episode #shorts",
        "UFC 335 Countdown - Full Episode Preview",
        "ONE WEEK! Watch Countdown now! #ufcwhitehouse",
        "UFC 335 Fighter Face-offs",
        "UFC 335 Embedded: Vlog Series - Episode 4",
    ],
)
def test_rechaza_trailers_shorts_y_lo_que_no_es_countdown(titulo):
    video = _video(titulo, video_id="noEsCuenta1")
    assert mc.match_countdown(EVENTO_1097, [video], _largo(video)) is None


def test_el_coreano_con_hashtag_no_cuela():
    """«#UFCCountdown» no es la palabra countdown, y lleva almohadilla."""
    coreano = [v for v in FEED_REAL if v.video_id == "yKdGcFags8w"]
    nombre = "UFC 325: Volkanovski vs. Lopes 2"
    evento = TargetEvent(1067, nombre, None, _D(2026, 1, 31))
    assert mc.match_countdown(evento, coreano, DURACIONES_REALES) is None


def test_dos_episodios_completos_distintos_no_se_elige_ninguno(caplog):
    dos = [
        _video(COUNTDOWN_TITULO),
        _video("UFC 335 Countdown: Full Episode", video_id="otroComplet"),
    ]
    assert mc.match_countdown(EVENTO_1097, dos, _largo(*dos)) is None
    assert "ambiguo" in caplog.text.lower()


def test_el_mismo_video_repetido_no_es_ambiguo():
    """RSS + API traen el mismo id dos veces: sigue siendo uno."""
    video = _video(COUNTDOWN_TITULO)
    assert mc.match_countdown(EVENTO_1097, [video, video], _largo(video)) == video


def test_sin_fecha_no_casa():
    evento = TargetEvent(1097, EVENTO_1097.name, EVENTO_1097.location, None)
    video = _video(COUNTDOWN_TITULO)
    assert mc.match_countdown(evento, [video], _largo(video)) is None


def test_las_23_subidas_reales_casan_9_de_9_y_ningun_falso_positivo():
    """La medicion entera: cada numerada contra TODAS las subidas reales."""
    for event_id, nombre, dia, esperado in NUMERADAS:
        evento = TargetEvent(event_id, nombre, None, dia)
        elegido = mc.match_countdown(evento, FEED_REAL, DURACIONES_REALES)
        assert (elegido.video_id if elegido else None) == esperado, nombre


# --- 2. Fight Nights: el automatico NO las rellena ------------------------------
# Revision de Codex (11-dic), hallazgo ALTO: «UFC Vegas Countdown» no dice de
# QUE velada del APEX es. Con dos seguidas, la de la semana que viene se la
# quedaba la primera; con dos el mismo dia, las dos. Hasta poder exigir una
# identidad inequivoca, las Fight Nights se fijan A MANO (fijar_videos_evento
# --countdown). La guarda de ciudad/marca sigue viva, pero solo para VETAR: un
# video que casa con una Fight Night vecina no es de nadie.

RIAD = TargetEvent(
    1105,
    "UFC Fight Night: Adesanya vs. Kopylov",
    "The Venue, Riyadh, Saudi Arabia",
    date(2026, 12, 5),
)
APEX = TargetEvent(
    1106,
    "UFC Fight Night: Brady vs. Bonfim",
    "Meta APEX, Las Vegas, NV, United States",
    date(2027, 1, 23),
)
APEX_B = TargetEvent(
    1107,
    "UFC Fight Night: Royval vs. Kape",
    "Meta APEX, Las Vegas, NV, United States",
    date(2027, 1, 30),
)
# El caso de Codex: el episodio de Royval-Kape (la del 30) subido el dia 20,
# dentro de la ventana de la del 23.
ROYVAL_KAPE = FeedVideo(
    "BBBBBBBBBBB",
    "UFC Vegas Countdown - Full Episode | Royval vs Kape",
    date(2027, 1, 20),
)


def test_match_countdown_no_elige_nada_para_una_fight_night():
    """Ni con el titulo perfecto ni con la duracion verificada."""
    video = _video("UFC Vegas Countdown - Full Episode", dia=date(2027, 1, 17))
    assert mc.match_countdown(APEX, [video], _largo(video)) is None
    riad = _video("UFC Riyadh Countdown - Full Episode", dia=date(2026, 11, 29))
    assert mc.match_countdown(RIAD, [riad], _largo(riad)) is None


def test_el_episodio_de_la_semana_siguiente_no_va_a_la_primera_fight_night():
    """Caso 1 de Codex: APEX el 23 y el 30; el de Royval-Kape (la del 30) sale
    el 20 y caia en la ventana de la del 23."""
    assert mc.match_countdown(APEX, [ROYVAL_KAPE], _largo(ROYVAL_KAPE)) is None


def test_la_guarda_de_ciudad_sigue_sirviendo_para_vetar():
    """_full_episode_of (la que usa run() para los rivales) sigue viendo que
    un «UFC Vegas Countdown» es de una Fight Night de Las Vegas."""
    video = _video("UFC Vegas Countdown - Full Episode", dia=date(2027, 1, 17))
    assert mc._full_episode_of(APEX, video)
    otra_ciudad = _video("UFC Paris Countdown - Full Episode", dia=date(2026, 11, 29))
    assert not mc._full_episode_of(RIAD, otra_ciudad)


@pytest.mark.parametrize(
    "titulo",
    [
        "UFC 335 Countdown - Full Episode Las Vegas",
        "UFC Vegas Countdown - Full Episode | UFC335",
        "UFC Vegas Countdown - Full Episode (ufc 336)",
    ],
)
def test_una_fight_night_no_reclama_el_countdown_de_una_numerada(titulo):
    """El UFC 335 tambien es en Las Vegas: su Countdown no es del APEX, ni con
    el numero pegado (caso de Codex: «| UFC335»)."""
    video = _video(titulo, dia=date(2027, 1, 17))
    assert not mc._full_episode_of(APEX, video)


@pytest.mark.parametrize(
    "titulo",
    [
        "Riyadh Season Boxing Countdown - Full Episode",
        "Zuffa Boxing Riyadh Countdown - Full Episode",
        "Riyadh Countdown - Full Episode",
    ],
)
def test_el_boxeo_del_mismo_canal_no_cuela(titulo):
    """Sin "ufc" en el titulo no es nuestro (el canal sube Zuffa Boxing)."""
    video = _video(titulo, dia=date(2026, 11, 29), video_id="boxeo000001")
    assert not mc._full_episode_of(RIAD, video)


# --- 3. Repositorio: first-writer-wins --------------------------------------


def _ultimos_params(conn):
    return [params for cur in conn.cursors for _, params in cur.executed][-1]


def test_set_event_countdown_video_es_first_writer_wins(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [])
    set_event_countdown_video(conn, 1097, COUNTDOWN, COUNTDOWN_TITULO)

    sql = fakedb.mutating_statements(conn)[0]
    assert "SET countdown_video_id = %s, countdown_video_title = %s" in sql
    assert "countdown_video_id IS NULL" in sql
    assert "NOT EXISTS" in sql and "o.countdown_video_id = %s" in sql
    assert _ultimos_params(conn) == (COUNTDOWN, COUNTDOWN_TITULO, 1097, COUNTDOWN)


def test_set_event_countdown_video_vacio_no_hace_nada(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [])
    assert set_event_countdown_video(conn, 1097, "", "x") is False
    assert fakedb.mutating_statements(conn) == []


class _BaseConUnEvento:
    """Una fila de events en memoria que respeta las guardas IS NULL del SQL."""

    def __init__(self, evento: TargetEvent, countdown: str | None = None):
        self.evento = evento
        self.countdown = countdown
        self.titulo = None

    def __call__(self, sql, params=None):
        plano = " ".join(sql.split())
        e = self.evento
        if plano.startswith("SELECT") and not _es_consulta_de_objetivos(plano):
            return [(e.id, e.name, e.location, e.event_date, self.countdown)]
        if plano.startswith("SELECT"):
            if self.countdown is not None:
                return []
            return [(e.id, e.name, e.location, e.event_date)]
        if plano.startswith("UPDATE"):
            if "countdown_video_id IS NULL" not in plano or self.countdown is not None:
                return []
            self.countdown, self.titulo = params[0], params[1]
            return [(1,)]
        raise AssertionError(f"SQL inesperado: {sql}")


def test_run_con_apply_escribe_id_y_titulo_y_hace_commit(fakedb):
    base = _BaseConUnEvento(EVENTO_1097)
    conn = fakedb.Connection(base)

    counts = mc.run(conn, apply=True, videos=FEED_REAL, durations=DURACIONES_REALES)

    assert counts["targets"] == 1
    assert counts["matched"] == 1
    assert counts["written"] == 1
    assert conn.commits == 1
    assert (base.countdown, base.titulo) == (COUNTDOWN, COUNTDOWN_TITULO)


def test_run_sin_apply_no_escribe_nada(fakedb):
    base = _BaseConUnEvento(EVENTO_1097)
    conn = fakedb.Connection(base)

    counts = mc.run(conn, apply=False, videos=FEED_REAL, durations=DURACIONES_REALES)

    assert counts["matched"] == 1
    assert counts["written"] == 0
    assert fakedb.mutating_statements(conn) == []
    assert conn.commits == 0


def test_run_no_pisa_un_countdown_ya_puesto(fakedb):
    base = _BaseConUnEvento(EVENTO_1097, countdown="yaPuesto001")
    conn = fakedb.Connection(base)

    counts = mc.run(conn, apply=True, videos=FEED_REAL, durations=DURACIONES_REALES)
    # Y aunque llegue a intentarlo, el UPDATE lleva la guarda.
    assert set_event_countdown_video(conn, 1097, COUNTDOWN, COUNTDOWN_TITULO) is False

    assert counts["targets"] == 0
    assert counts["written"] == 0
    assert base.countdown == "yaPuesto001"


def test_la_consulta_de_objetivos_mira_de_ayer_a_14_dias_y_solo_los_null(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [])
    assert mc.get_target_events(conn) == []

    sql = " ".join(fakedb.executed_statements(conn)[0].split())
    assert "countdown_video_id IS NULL" in sql
    assert "CURRENT_DATE - 1" in sql and "CURRENT_DATE + 14" in sql


def test_la_consulta_de_vecinas_cubre_las_ventanas_que_se_solapan(fakedb):
    """Una velada objetivo va de ayer a +14; otra cuya ventana comparta algun
    dia con la suya esta a 6 dias como mucho: de -7 a +20, sin mirar la
    columna (las ya puestas y las pasadas tambien cuentan)."""
    conn = fakedb.Connection(lambda sql, params=None: [])
    assert mc.get_neighbor_events(conn) == []

    sql, params = conn.cursors[0].executed[0]
    plano = " ".join(sql.split())
    assert "countdown_video_id IS NULL" not in plano
    assert "countdown_video_id" in plano
    assert params == (1 + 6, 14 + 6)


def _es_consulta_de_objetivos(sql):
    return "countdown_video_id IS NULL" in " ".join(sql.split())


def _responder_filas(filas):
    """SELECT de objetivos -> las filas; SELECT de vecinas -> las mismas con su
    Countdown (NULL); UPDATE -> una fila tocada."""

    def responder(sql, params=None):
        if not sql.strip().upper().startswith("SELECT"):
            return [(1,)]
        if _es_consulta_de_objetivos(sql):
            return list(filas)
        return [tuple(f) + (None,) for f in filas]

    return responder


def test_run_salta_las_fight_nights_y_lo_dice_en_el_log(fakedb, caplog):
    """Dos veladas del APEX con dos dias de diferencia y un «UFC Vegas
    Countdown» dentro de las dos: el automatico ni lo intenta, y el log dice
    como fijarlo a mano."""
    otra = TargetEvent(
        1109, "UFC Fight Night: TBD vs. TBD", APEX.location, date(2027, 1, 25)
    )
    filas = [(e.id, e.name, e.location, e.event_date) for e in (APEX, otra)]

    conn = fakedb.Connection(_responder_filas(filas))
    video = _video("UFC Vegas Countdown - Full Episode", dia=date(2027, 1, 19))

    with caplog.at_level("INFO", logger=mc.LOGGER.name):
        counts = mc.run(conn, apply=True, videos=[video], durations=_largo(video))

    assert counts["written"] == 0
    assert counts["fight_night"] == 2
    assert fakedb.mutating_statements(conn) == []
    assert "fijar_videos_evento --countdown" in caplog.text


def test_un_conflicto_de_unicidad_no_tumba_la_pasada(fakedb, caplog):
    """Migracion 039: el indice UNICO rechaza un id que otra fila confirmo
    entre medias (dos transacciones a la vez pasan el NOT EXISTS). Esa velada
    se salta con rollback y la siguiente se escribe."""
    ufc_336 = TargetEvent(1098, "UFC 336: Uno vs. Dos", None, date(2026, 12, 19))
    del_336 = FeedVideo(
        "Cd336Cd336X", "UFC 336 Countdown - Full Episode", date(2026, 12, 13)
    )
    filas = [(e.id, e.name, e.location, e.event_date) for e in (EVENTO_1097, ufc_336)]
    responder_normal = _responder_filas(filas)

    def responder(sql, params=None):
        if sql.strip().upper().startswith("UPDATE") and params[2] == 1097:
            raise psycopg2.errors.UniqueViolation(
                "duplicate key value violates unique constraint "
                '"events_countdown_video_id_key"'
            )
        return responder_normal(sql, params)

    conn = fakedb.Connection(responder)
    videos = [_video(COUNTDOWN_TITULO), del_336]

    counts = mc.run(conn, apply=True, videos=videos, durations=_largo(*videos))

    assert counts["conflict"] == 1
    assert counts["written"] == 1
    assert conn.rollbacks == 1
    assert conn.commits == 1
    assert "039" in caplog.text or "unic" in caplog.text.lower()


# --- 3b. Varias pasadas, una por dia, como el cron ----------------------------


class _TablaEvents:
    """La tabla events en memoria, con su CURRENT_DATE (``hoy``) movible.

    Respeta lo que hace la base de verdad: la consulta de objetivos (de ayer a
    14 dias y con la columna a NULL), la de vecinas (por fecha, con lo que
    tengan puesto) y el UPDATE con IS NULL + NOT EXISTS."""

    def __init__(self, eventos, puestos=None):
        self.eventos = {e.id: e for e in eventos}
        self.countdown = {e.id: None for e in eventos}
        self.countdown.update(puestos or {})
        self.hoy = None

    def __call__(self, sql, params=None):
        plano = " ".join(sql.split())
        if plano.startswith("SELECT"):
            if _es_consulta_de_objetivos(plano):
                lo, hi = self.hoy - timedelta(days=1), self.hoy + timedelta(days=14)
                return [
                    (e.id, e.name, e.location, e.event_date)
                    for e in self.eventos.values()
                    if lo <= e.event_date <= hi and self.countdown[e.id] is None
                ]
            atras, delante = params
            lo = self.hoy - timedelta(days=atras)
            hi = self.hoy + timedelta(days=delante)
            return [
                (e.id, e.name, e.location, e.event_date, self.countdown[e.id])
                for e in self.eventos.values()
                if lo <= e.event_date <= hi
            ]
        if plano.startswith("UPDATE"):
            video_id, _titulo, event_id, _otra_vez = params
            if self.countdown[event_id] is not None:
                return []
            if video_id in self.countdown.values():
                return []
            self.countdown[event_id] = video_id
            return [(1,)]
        raise AssertionError(f"SQL inesperado: {sql}")


def _cron_dia_a_dia(fakedb, tabla, subidas, desde, hasta):
    """Una pasada con --apply cada dia; cada dia el canal solo tiene lo ya
    publicado, y todos los videos duran 40 min (duracion verificada)."""
    dia = desde
    while dia <= hasta:
        tabla.hoy = dia
        conn = fakedb.Connection(tabla)
        hoy = [v for v in subidas if v.published <= dia]
        mc.run(conn, apply=True, videos=hoy, durations=_largo(*hoy))
        dia += timedelta(days=1)
    return {i: tabla.countdown[i] for i in sorted(tabla.countdown)}


def test_caso_de_codex_dos_fight_nights_del_apex_a_una_semana(fakedb):
    """Caso 1 de Codex: APEX el 23 y el 30 de enero. El episodio de
    Royval-Kape (la del 30) sale el 20 y caia en la ventana de la del 23, que
    se lo quedaba. Ahora ninguna recibe nada del automatico."""
    tabla = _TablaEvents([APEX, APEX_B])

    final = _cron_dia_a_dia(
        fakedb, tabla, [ROYVAL_KAPE], date(2027, 1, 14), date(2027, 1, 31)
    )

    assert final == {APEX.id: None, APEX_B.id: None}


def test_caso_de_codex_dos_fight_nights_el_mismo_dia(fakedb):
    """Caso 2 de Codex: las dos el mismo dia; el titulo nombra solo a la
    segunda pareja y pasaba la guarda de las dos."""
    mismo_dia = TargetEvent(1108, APEX_B.name, APEX.location, APEX.event_date)
    tabla = _TablaEvents([APEX, mismo_dia])

    final = _cron_dia_a_dia(
        fakedb, tabla, [ROYVAL_KAPE], date(2027, 1, 14), date(2027, 1, 24)
    )

    assert final == {APEX.id: None, mismo_dia.id: None}


UFC_340 = TargetEvent(1120, "UFC 340: Uno vs. Dos", APEX.location, date(2027, 1, 23))
UFC_341 = TargetEvent(1121, "UFC 341: Tres vs. Cua", APEX.location, date(2027, 1, 30))
CD_340 = FeedVideo("Cd340Cd340X", "UFC 340 Countdown - Full Episode", date(2027, 1, 17))
CD_341 = FeedVideo("Cd341Cd341X", "UFC 341 Countdown - Full Episode", date(2027, 1, 24))


def test_dos_numeradas_seguidas_cada_una_con_su_countdown(fakedb):
    tabla = _TablaEvents([UFC_340, UFC_341])

    final = _cron_dia_a_dia(
        fakedb, tabla, [CD_340, CD_341], date(2027, 1, 14), date(2027, 1, 31)
    )

    assert final == {UFC_340.id: CD_340.video_id, UFC_341.id: CD_341.video_id}


def test_un_video_ya_puesto_en_otra_velada_no_cuenta_como_candidato(fakedb):
    """El operador fijo a mano el video X en la velada 340 (aunque sea del
    341). X no compite con el Countdown que el 341 encuentre despues (si
    compitiera, «dos episodios completos» -> ninguno)."""
    a_mano = FeedVideo(
        "XXXXXXXXXXX", "UFC 341 Countdown: Full Episode", date(2027, 1, 24)
    )
    tabla = _TablaEvents([UFC_340, UFC_341], puestos={UFC_340.id: "XXXXXXXXXXX"})

    final = _cron_dia_a_dia(
        fakedb, tabla, [a_mano, CD_341], date(2027, 1, 24), date(2027, 1, 24)
    )

    assert final == {UFC_340.id: "XXXXXXXXXXX", UFC_341.id: CD_341.video_id}


# --- 4. main: cuota, feeds y salida -------------------------------------------


class _Ctx:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self._conn

    def __exit__(self, *exc):
        return False


_AJUSTES = SimpleNamespace(database_url="postgresql://falsa/no-existe")


@pytest.fixture
def lanzar(monkeypatch, fakedb):
    """Corre main() sin red ni Postgres. Devuelve (conn, llamadas)."""

    def correr(
        *argv,
        filas=(),
        rss=(),
        api=(),
        clave="quota-key",
        duraciones=None,
        hoy=date(2026, 12, 11),
    ):
        llamadas: dict = {"rss": 0, "uploads": [], "durations": []}
        if clave:
            monkeypatch.setenv("YOUTUBE_API_KEY", clave)
        else:
            monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)

        conn = fakedb.Connection(_responder_filas(filas))

        def feed(*a, **k):
            llamadas["rss"] += 1
            return list(rss)

        def uploads(api_key, **kwargs):
            llamadas["uploads"].append(kwargs)
            return list(api)

        def durations(api_key, ids, **kwargs):
            llamadas["durations"].append(list(ids))
            return dict(duraciones or {})

        monkeypatch.setattr(mc, "fetch_channel_feed", feed)
        monkeypatch.setattr(mc, "fetch_channel_uploads", uploads)
        monkeypatch.setattr(mc, "fetch_video_durations", durations)
        monkeypatch.setattr(mc, "get_settings", lambda: _AJUSTES)
        monkeypatch.setattr(mc, "connect", lambda url: _Ctx(conn))
        monkeypatch.setattr(mc, "_today", lambda: hoy)
        mc.main(list(argv))
        return conn, llamadas

    return correr


FILA_1097 = (1097, EVENTO_1097.name, EVENTO_1097.location, EVENTO_1097.event_date)


def _sin_red(llamadas):
    return llamadas == {"rss": 0, "uploads": [], "durations": []}


def test_main_sin_objetivos_no_gasta_cuota(lanzar):
    conn, llamadas = lanzar("--apply", filas=[])
    assert _sin_red(llamadas)
    assert conn.commits == 0


def test_main_sin_ninguna_ventana_abierta_no_llama_a_youtube(lanzar, caplog):
    """Revision de Codex (11-dic): la unica velada esta a 14 dias, su ventana
    empieza dentro de 5 y aun no puede haber candidatos. Ni RSS ni API."""
    lejana = (1099, "UFC 337: Cinco vs. Seis", None, date(2026, 12, 25))
    with caplog.at_level("INFO", logger=mc.LOGGER.name):
        conn, llamadas = lanzar("--apply", filas=[lejana], hoy=date(2026, 12, 11))
    assert _sin_red(llamadas)
    assert conn.commits == 0
    assert "ventana" in caplog.text.lower()


def test_main_el_primer_dia_de_la_ventana_si_llama(lanzar):
    """El borde: velada - 9 dias == hoy -> ya puede haber Countdown."""
    lejana = (1099, "UFC 337: Cinco vs. Seis", None, date(2026, 12, 20))
    otro = _video(
        "Every Diego Lopes Finish!", dia=date(2026, 12, 11), video_id="G1eDScO8hk8"
    )
    _conn, llamadas = lanzar(
        "--apply", filas=[lejana], api=[otro], hoy=date(2026, 12, 11)
    )
    assert llamadas["rss"] == 1
    assert len(llamadas["uploads"]) == 1
    # Ningun Full Episode compatible: ni siquiera el lote de duraciones.
    assert llamadas["durations"] == []


def test_main_solo_con_fight_nights_no_llama_a_youtube(lanzar):
    """El automatico solo rellena numeradas: sin ninguna, nada que buscar."""
    fila = (APEX.id, APEX.name, APEX.location, date(2026, 12, 12))
    conn, llamadas = lanzar("--apply", filas=[fila])
    assert _sin_red(llamadas)
    assert fakedb_sin_escrituras(conn)


def fakedb_sin_escrituras(conn):
    return all(
        not sql.strip().upper().startswith("UPDATE")
        for cur in conn.cursors
        for sql, _ in cur.executed
    )


def test_main_con_apply_rescata_por_la_api_y_escribe(lanzar, fakedb):
    """El RSS ya no lo tiene (solo guarda ~15 videos): lo trae la API."""
    conn, llamadas = lanzar(
        "--apply",
        filas=[FILA_1097],
        rss=[
            _video(
                "Every Diego Lopes Finish!",
                dia=date(2026, 12, 11),
                video_id="G1eDScO8hk8",
            )
        ],
        api=FEED_REAL,
        duraciones=DURACIONES_REALES,
    )

    assert len(llamadas["uploads"]) == 1
    desde = llamadas["uploads"][0]["published_after"]
    assert desde <= EVENTO_1097.event_date - timedelta(days=mc._DAYS_BEFORE)
    # Revision de Codex (11-dic): la duracion SOLO de los Full Episode que
    # casan con alguna velada objetivo. Ni las piezas del mismo dia, ni los
    # episodios de otras veladas, ni lo que no es Countdown.
    assert llamadas["durations"] == [[COUNTDOWN]]
    escrituras = fakedb.mutating_statements(conn)
    assert len(escrituras) == 1 and "countdown_video_id" in escrituras[0]
    assert conn.commits == 1


def test_main_sin_apply_no_escribe(lanzar, fakedb, capsys):
    conn, _ = lanzar(filas=[FILA_1097], api=FEED_REAL, duraciones=DURACIONES_REALES)
    assert fakedb.mutating_statements(conn) == []
    assert "Dry-run" in capsys.readouterr().out


def test_main_sin_clave_no_escribe_ni_llama_a_youtube(lanzar, fakedb, caplog):
    """Sin YOUTUBE_API_KEY no hay duracion VERIFICADA, y sin ella el
    automatico no escribe (revision de Codex, 11-dic): ni se pide el RSS."""
    conn, llamadas = lanzar(
        "--apply", filas=[FILA_1097], rss=[_video(COUNTDOWN_TITULO)], clave=""
    )
    assert _sin_red(llamadas)
    assert fakedb.mutating_statements(conn) == []
    assert "YOUTUBE_API_KEY" in caplog.text


def test_main_si_videos_list_no_da_la_duracion_no_escribe(lanzar, fakedb):
    conn, llamadas = lanzar(
        "--apply", filas=[FILA_1097], api=FEED_REAL, duraciones={}
    )
    assert llamadas["durations"] == [[COUNTDOWN]]
    assert fakedb.mutating_statements(conn) == []


def test_main_sin_rss_ni_api_con_objetivos_sale_con_error(lanzar):
    with pytest.raises(SystemExit) as salida:
        lanzar("--apply", filas=[FILA_1097], rss=[], api=[])
    assert salida.value.code not in (0, None)


def test_main_si_la_api_revienta_sigue_con_el_rss(monkeypatch, fakedb):
    def revienta(*a, **k):
        raise RuntimeError("quota")

    monkeypatch.setattr(mc, "fetch_channel_uploads", revienta)
    monkeypatch.setenv("YOUTUBE_API_KEY", "quota-key")
    rss = [_video(COUNTDOWN_TITULO)]
    conn = fakedb.Connection(_responder_filas([FILA_1097]))
    monkeypatch.setattr(mc, "fetch_channel_feed", lambda *a, **k: rss)
    monkeypatch.setattr(
        mc, "fetch_video_durations", lambda *a, **k: {COUNTDOWN: COUNTDOWN_SEGUNDOS}
    )
    monkeypatch.setattr(mc, "get_settings", lambda: SimpleNamespace(database_url="x"))
    monkeypatch.setattr(mc, "connect", lambda url: _Ctx(conn))
    monkeypatch.setattr(mc, "_today", lambda: date(2026, 12, 11))

    mc.main(["--apply"])

    assert len(fakedb.mutating_statements(conn)) == 1


def test_el_modulo_se_lanza_como_cli():
    assert callable(mc.main)
    modulo = RAIZ / "src" / "scrapers" / "match_countdown.py"
    texto = modulo.read_text(encoding="utf-8")
    assert 'if __name__ == "__main__":' in texto


# --- 5. El cron: su PROPIO workflow, refresh-countdown.yml ----------------------
# Revision de Codex (11-dic): como paso de refresh-faceoffs.yml compartia los
# 10 minutos del job y la cola (concurrency) del careo. Ahora va aparte, con su
# limite y su grupo, y refresh-faceoffs.yml vuelve a ser el de main.

WORKFLOWS = RAIZ / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "refresh-countdown.yml"


def _flujo(fichero=WORKFLOW):
    return yaml.safe_load(fichero.read_text(encoding="utf-8"))


def _disparadores(flujo):
    return flujo.get("on", flujo.get(True))


def test_el_countdown_tiene_su_propio_workflow_con_limite_y_grupo():
    flujo = _flujo()
    assert flujo["concurrency"]["group"] == "match-countdown"
    assert flujo["concurrency"]["cancel-in-progress"] is False
    (job,) = flujo["jobs"].values()
    assert 0 < job["timeout-minutes"] <= 10
    pasos = job["steps"]
    paso = next(p for p in pasos if "match_countdown" in p.get("run", ""))
    assert paso["run"].strip() == "python -m src.scrapers.match_countdown --apply"
    assert paso["env"]["YOUTUBE_API_KEY"] == "${{ secrets.YOUTUBE_API_KEY }}"
    assert paso["env"]["DATABASE_URL"] == "${{ secrets.DATABASE_URL }}"


def test_el_countdown_corre_dos_veces_al_dia_y_a_mano():
    disparadores = _disparadores(_flujo())
    crons = [c["cron"] for c in disparadores["schedule"]]
    assert crons == ["15 7 * * *", "15 19 * * *"]
    assert "workflow_dispatch" in disparadores
    assert not (disparadores["workflow_dispatch"] or {}).get("inputs")


def test_el_grupo_del_countdown_no_es_el_del_careo():
    careo = _flujo(WORKFLOWS / "refresh-faceoffs.yml")
    assert _flujo()["concurrency"]["group"] != careo["concurrency"]["group"]


def test_el_workflow_del_careo_ya_no_lanza_el_countdown():
    texto = (WORKFLOWS / "refresh-faceoffs.yml").read_text(encoding="utf-8")
    assert "match_countdown" not in texto
    flujo = _flujo(WORKFLOWS / "refresh-faceoffs.yml")
    crons = [c["cron"] for c in _disparadores(flujo)["schedule"]]
    assert crons == [
        "0 20 * * *", "0 23 * * *", "0 2 * * *", "0 11 * * *", "30 18 * * 5"
    ]
    assert flujo["name"] == "Match face-off videos"
    assert flujo["jobs"]["match"]["timeout-minutes"] == 10


# --- 6. La migracion 038 ---------------------------------------------------


def test_la_migracion_038_anade_las_dos_columnas_sin_valor_por_defecto():
    texto = (RAIZ / "db" / "migrations" / "038_events_countdown_video.sql").read_text(
        encoding="utf-8"
    )
    sql = "\n".join(
        linea for linea in texto.splitlines() if not linea.lstrip().startswith("--")
    )
    plano = " ".join(sql.split())
    for columna in ("countdown_video_id", "countdown_video_title"):
        assert f"ALTER TABLE events ADD COLUMN IF NOT EXISTS {columna} TEXT;" in plano
        assert f"COMMENT ON COLUMN events.{columna} IS" in plano
    sentencias = " ".join(
        s for s in plano.split(";") if not s.strip().startswith("COMMENT ON")
    ).upper()
    assert "DEFAULT" not in sentencias and "NOT NULL" not in sentencias
    assert "DROP " not in sentencias and "UPDATE " not in sentencias
    assert "SET LOCK_TIMEOUT" in sentencias


# --- 6b. Los numeros: los que prueban y los que vetan ---------------------------


@pytest.mark.parametrize(
    "titulo, separados, todos",
    [
        ("UFC 335 Countdown - Full Episode", {"335"}, {"335"}),
        ("UFC335 Countdown", set(), {"335"}),
        ("#ufc336 lo que sea", set(), {"336"}),
        ("UFC 335 Countdown | UFC336", {"335"}, {"335", "336"}),
        ("UFC Vegas Countdown", set(), set()),
        ("Crypto.com UFC 331 Countdown", {"331"}, {"331"}),
    ],
)
def test_los_numeros_de_un_titulo(titulo, separados, todos):
    assert ufc_numbers.separated_numbers(titulo) == separados
    assert ufc_numbers.all_numbers(titulo) == todos


def test_otros_numeros_solo_para_las_numeradas():
    assert ufc_numbers.other_numbers("UFC 335: A vs. B", "UFC 334 Countdown") == {"334"}
    assert ufc_numbers.other_numbers("UFC 335: A vs. B", "UFC 335 Countdown") == set()
    assert ufc_numbers.other_numbers("UFC Fight Night: A vs. B", "UFC 334") == set()
    assert ufc_numbers.event_number("Polymarket UFC 334: Gane vs. Hokit") == "334"
    assert ufc_numbers.event_number("UFC Fight Night: Brady vs. Bonfim") is None


# --- 7. La migracion 039: un Countdown, una velada -----------------------------
# Revision de Codex (11-dic): el NOT EXISTS del UPDATE no lo garantiza con dos
# transacciones a la vez, y el manual podia duplicarlo. Lo garantiza el indice.

MIGRACION_039 = RAIZ / "db" / "migrations" / "039_events_countdown_video_unique.sql"


def _sentencias_039():
    texto = MIGRACION_039.read_text(encoding="utf-8")
    sql = "\n".join(
        linea for linea in texto.splitlines() if not linea.lstrip().startswith("--")
    )
    return " ".join(sql.split()).upper()


def test_la_039_crea_un_indice_unico_parcial_sobre_el_countdown():
    plano = _sentencias_039()
    assert "CREATE UNIQUE INDEX IF NOT EXISTS EVENTS_COUNTDOWN_VIDEO_ID_KEY" in plano
    assert "ON EVENTS (COUNTDOWN_VIDEO_ID)" in plano
    assert "WHERE COUNTDOWN_VIDEO_ID IS NOT NULL" in plano


def test_la_039_lleva_lock_timeout_y_no_toca_datos():
    plano = _sentencias_039()
    assert "SET LOCK_TIMEOUT" in plano
    # events tiene ~800 filas: el indice se construye en milisegundos y
    # CONCURRENTLY no puede ir dentro de una transaccion.
    assert "CONCURRENTLY" not in plano
    for prohibido in ("DROP ", "UPDATE ", "DELETE ", "ALTER TABLE"):
        assert prohibido not in plano

