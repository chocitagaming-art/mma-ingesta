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
     short, uno fuera de la ventana [velada - 14 d, velada + 1 d], trailers y
     el boxeo que sube el mismo canal;
  4. no pisa un Countdown ya puesto, y un video no va a dos veladas;
  5. sin objetivos no se gasta ni una unidad de cuota.

LOS DATOS REALES salen de una medicion del 11-dic-2026 sobre las ~4.000
ultimas subidas del canal (playlistItems + videos.list): los 23 titulos con
"countdown" de ene a dic-2026, con su fecha y su duracion.

NI RED NI POSTGRES: feeds, duraciones y conexion se inyectan o se falsean.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from src.scrapers import match_countdown as mc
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


def test_sin_clave_de_api_la_duracion_no_bloquea():
    """Sin YOUTUBE_API_KEY no hay duraciones: la guarda se abre (como el careo)."""
    elegido = mc.match_countdown(EVENTO_1097, [_video(COUNTDOWN_TITULO)], None)
    assert elegido is not None and elegido.video_id == COUNTDOWN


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
    assert mc.match_countdown(EVENTO_1097, [video]) is None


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
    assert mc.match_countdown(EVENTO_1097, [video]) is None


def test_rechaza_un_short_de_40_segundos():
    short = _video(COUNTDOWN_TITULO, video_id="shortCd0040")
    assert mc.match_countdown(EVENTO_1097, [short], {"shortCd0040": 40}) is None


def test_el_umbral_de_duracion_es_el_de_la_web_e_inclusivo():
    assert mc.MIN_DURATION_SECONDS == 75
    video = _video(COUNTDOWN_TITULO)
    assert mc.match_countdown(EVENTO_1097, [video], {COUNTDOWN: 75}) is not None
    assert mc.match_countdown(EVENTO_1097, [video], {COUNTDOWN: 74}) is None


def test_rechaza_uno_publicado_20_dias_antes():
    viejo = _video(COUNTDOWN_TITULO, dia=date(2026, 11, 22))
    assert mc.match_countdown(EVENTO_1097, [viejo]) is None


@pytest.mark.parametrize(
    "delta, casa",
    [(-14, True), (-15, False), (-6, True), (0, True), (1, True), (2, False)],
)
def test_la_ventana_es_de_14_dias_antes_a_1_despues(delta, casa):
    video = _video(COUNTDOWN_TITULO, dia=EVENTO_1097.event_date + timedelta(days=delta))
    assert (mc.match_countdown(EVENTO_1097, [video]) is not None) is casa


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
    assert mc.match_countdown(EVENTO_1097, [video]) is None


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
    assert mc.match_countdown(EVENTO_1097, dos) is None
    assert "ambiguo" in caplog.text.lower()


def test_el_mismo_video_repetido_no_es_ambiguo():
    """RSS + API traen el mismo id dos veces: sigue siendo uno."""
    video = _video(COUNTDOWN_TITULO)
    assert mc.match_countdown(EVENTO_1097, [video, video]) == video


def test_sin_fecha_no_casa():
    evento = TargetEvent(1097, EVENTO_1097.name, EVENTO_1097.location, None)
    assert mc.match_countdown(evento, [_video(COUNTDOWN_TITULO)]) is None


def test_las_23_subidas_reales_casan_9_de_9_y_ningun_falso_positivo():
    """La medicion entera: cada numerada contra TODAS las subidas reales."""
    for event_id, nombre, dia, esperado in NUMERADAS:
        evento = TargetEvent(event_id, nombre, None, dia)
        elegido = mc.match_countdown(evento, FEED_REAL, DURACIONES_REALES)
        assert (elegido.video_id if elegido else None) == esperado, nombre


# --- 2. Fight Nights sin numero: ciudad o marca, como el careo ----------------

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


def test_fight_night_casa_por_la_ciudad():
    video = _video("UFC Riyadh Countdown - Full Episode", dia=date(2026, 11, 29))
    assert mc.match_countdown(RIAD, [video]) is not None


def test_fight_night_del_apex_casa_por_vegas():
    video = _video("UFC Vegas Countdown - Full Episode", dia=date(2027, 1, 17))
    assert mc.match_countdown(APEX, [video]) is not None


def test_fight_night_rechaza_el_countdown_de_una_numerada():
    """El UFC 335 tambien es en Las Vegas: su Countdown no es del APEX."""
    video = _video("UFC 335 Countdown - Full Episode Las Vegas", dia=date(2027, 1, 17))
    assert mc.match_countdown(APEX, [video]) is None


def test_fight_night_rechaza_otra_ciudad():
    video = _video("UFC Paris Countdown - Full Episode", dia=date(2026, 11, 29))
    assert mc.match_countdown(RIAD, [video]) is None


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
    assert mc.match_countdown(RIAD, [video]) is None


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
        if plano.startswith("SELECT"):
            assert "countdown_video_id IS NULL" in plano
            if self.countdown is not None:
                return []
            e = self.evento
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


def test_un_video_que_casa_con_dos_veladas_no_va_a_ninguna(fakedb):
    """Dos veladas del APEX en la misma ventana y un «UFC Vegas Countdown»."""
    otra = TargetEvent(
        1109, "UFC Fight Night: TBD vs. TBD", APEX.location, date(2027, 1, 30)
    )
    filas = [(e.id, e.name, e.location, e.event_date) for e in (APEX, otra)]

    def responder(sql, params=None):
        return filas if sql.strip().upper().startswith("SELECT") else [(1,)]

    conn = fakedb.Connection(responder)
    video = _video("UFC Vegas Countdown - Full Episode", dia=date(2027, 1, 19))

    counts = mc.run(conn, apply=True, videos=[video])

    assert counts["written"] == 0
    assert fakedb.mutating_statements(conn) == []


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

    def correr(*argv, filas=(), rss=(), api=(), clave="quota-key", duraciones=None):
        llamadas: dict = {"uploads": [], "durations": []}
        if clave:
            monkeypatch.setenv("YOUTUBE_API_KEY", clave)
        else:
            monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)

        def responder(sql, params=None):
            if sql.strip().upper().startswith("SELECT"):
                return list(filas)
            return [(1,)]

        conn = fakedb.Connection(responder)

        def uploads(api_key, **kwargs):
            llamadas["uploads"].append(kwargs)
            return list(api)

        def durations(api_key, ids, **kwargs):
            llamadas["durations"].append(list(ids))
            return dict(duraciones or {})

        monkeypatch.setattr(mc, "fetch_channel_feed", lambda *a, **k: list(rss))
        monkeypatch.setattr(mc, "fetch_channel_uploads", uploads)
        monkeypatch.setattr(mc, "fetch_video_durations", durations)
        monkeypatch.setattr(mc, "get_settings", lambda: _AJUSTES)
        monkeypatch.setattr(mc, "connect", lambda url: _Ctx(conn))
        mc.main(list(argv))
        return conn, llamadas

    return correr


FILA_1097 = (1097, EVENTO_1097.name, EVENTO_1097.location, EVENTO_1097.event_date)


def test_main_sin_objetivos_no_gasta_cuota(lanzar):
    conn, llamadas = lanzar("--apply", filas=[])
    assert llamadas["uploads"] == []
    assert llamadas["durations"] == []
    assert conn.commits == 0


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
    assert desde <= EVENTO_1097.event_date - timedelta(days=14)
    # Solo se pregunta la duracion de los titulos con "countdown": 1 unidad.
    assert COUNTDOWN in llamadas["durations"][0]
    assert "G1eDScO8hk8" not in llamadas["durations"][0]
    escrituras = fakedb.mutating_statements(conn)
    assert len(escrituras) == 1 and "countdown_video_id" in escrituras[0]
    assert conn.commits == 1


def test_main_sin_apply_no_escribe(lanzar, fakedb, capsys):
    conn, _ = lanzar(filas=[FILA_1097], api=FEED_REAL, duraciones=DURACIONES_REALES)
    assert fakedb.mutating_statements(conn) == []
    assert "Dry-run" in capsys.readouterr().out


def test_main_sin_clave_va_solo_con_el_rss(lanzar, fakedb):
    conn, llamadas = lanzar(
        "--apply", filas=[FILA_1097], rss=[_video(COUNTDOWN_TITULO)], clave=""
    )
    assert llamadas["uploads"] == []
    assert llamadas["durations"] == []
    assert len(fakedb.mutating_statements(conn)) == 1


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
    conn = fakedb.Connection(
        lambda sql, params=None: [FILA_1097]
        if sql.strip().upper().startswith("SELECT")
        else [(1,)]
    )
    monkeypatch.setattr(mc, "fetch_channel_feed", lambda *a, **k: rss)
    monkeypatch.setattr(mc, "fetch_video_durations", lambda *a, **k: {})
    monkeypatch.setattr(mc, "get_settings", lambda: SimpleNamespace(database_url="x"))
    monkeypatch.setattr(mc, "connect", lambda url: _Ctx(conn))

    mc.main(["--apply"])

    assert len(fakedb.mutating_statements(conn)) == 1


def test_el_modulo_se_lanza_como_cli():
    assert callable(mc.main)
    modulo = RAIZ / "src" / "scrapers" / "match_countdown.py"
    texto = modulo.read_text(encoding="utf-8")
    assert 'if __name__ == "__main__":' in texto


# --- 5. El cron: un paso mas en refresh-faceoffs.yml --------------------------

WORKFLOW = RAIZ / ".github" / "workflows" / "refresh-faceoffs.yml"


def _pasos():
    flujo = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return flujo, flujo["jobs"]["match"]["steps"]


def test_el_workflow_lanza_el_countdown_despues_del_careo():
    _flujo, pasos = _pasos()
    comandos = [p.get("run", "") for p in pasos]
    careo = next(i for i, c in enumerate(comandos) if "match_faceoffs --apply" in c)
    cuenta = next(i for i, c in enumerate(comandos) if "match_countdown --apply" in c)
    assert cuenta > careo


def test_el_paso_del_countdown_no_tumba_el_job_y_usa_la_misma_clave():
    _flujo, pasos = _pasos()
    paso = next(p for p in pasos if "match_countdown" in p.get("run", ""))
    assert paso.get("continue-on-error") is True
    # Corre aunque el careo haya fallado: son independientes.
    assert "!cancelled()" in str(paso.get("if", ""))
    assert paso["env"]["YOUTUBE_API_KEY"] == "${{ secrets.YOUTUBE_API_KEY }}"
    assert paso["env"]["DATABASE_URL"] == "${{ secrets.DATABASE_URL }}"


def test_los_crons_no_cambian():
    flujo, _pasos_ = _pasos()
    disparadores = flujo.get("on", flujo.get(True))
    crons = [c["cron"] for c in disparadores["schedule"]]
    assert crons == [
        "0 20 * * *", "0 23 * * *", "0 2 * * *", "0 11 * * *", "30 18 * * 5"
    ]
    assert flujo["name"] == "Match face-off videos"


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

