"""El reloj de ESPN es una CUENTA ATRAS, y fights.end_time es el TRANSCURRIDO.

Caso real (evento 1062, 25-jul-2026): 8 de los 12 combates quedaron con la hora
de finalizacion invertida en produccion. El estelar decia 2:17 cuando fue 2:41;
cinco pares sumaban 4:58-4:59, la firma inconfundible del reloj al reves.

Por que no se veia antes: el bucle sella is_final en la PRIMERA pasada 'post' y
ya no vuelve a pedir la pelea, asi que congela la cuenta atras. Con el intervalo
de 120 s del UFC 329 daba tiempo a que ESPN publicara el oficial; bajarlo a 20 s
lo provoco.

Por que no basta con invertir siempre: en las DECISIONES ESPN si manda el
transcurrido ('5:00'), y por eso 4 de los 12 estaban bien. Invertir a ciegas los
habria roto.

Segunda vuelta (UFC 330, evento 1064): el discriminador era la IGUALDAD EXACTA
con el ultimo reloj de 'in', y ESPN se corrige a si mismo al pasar a 'post'. La
15318 congelo 3:18 y publico 3:24: seis segundos de deriva bastaron para darlo
por oficial y sellar 3:24 cuando fue 1:36. Ahora se comparan las dos hipotesis
entre si (la mas cercana al ultimo 'in' gana) en vez de exigir igualdad.
"""

import re
import sqlite3
from collections import Counter

import pytest

from src.scrapers import espn_live_results
from src.scrapers.espn_live_results import LiveFight, elapsed_end_time
from src.scrapers.repositories.live_stats import last_in_progress_clock


# --------------------------------------------------- finalizaciones (cuenta atras)


def test_frozen_countdown_is_converted_to_elapsed():
    # Estelar real: ESPN congelo 2:17 restantes; lo oficial fue 2:41. El reloj
    # de 'post' es EXACTAMENTE el ultimo de 'in': esa igualdad es la firma de
    # que esta congelado.
    assert elapsed_end_time("2:17", "KO/TKO", previous_clock="2:17") == "2:43"


def test_frozen_conversion_matches_the_other_real_cases():
    # Los mismos pares del 1062. La conversion cae a 1-2 s de lo oficial: el
    # reloj se congela en el instante en que ESPN registra el final, no en el
    # que lo canta el arbitro. ufcstats la sustituye al consolidar.
    assert elapsed_end_time("0:37", "KO/TKO", previous_clock="0:37") == "4:23"
    assert elapsed_end_time("3:46", "KO/TKO", previous_clock="3:46") == "1:14"
    assert elapsed_end_time("3:37", "Submission", previous_clock="3:37") == "1:23"


def test_espn_correcting_its_own_frozen_clock_is_still_a_countdown():
    # LA 15318 DEL UFC 330 (16-ago-2026), el fallo que rompio la igualdad
    # exacta. Serie real de las muestras:
    #   in   R3 3:18 STATUS_END_OF_ROUND 00:28:52Z  <- el reloj se para aqui
    #   in   R3 3:18 STATUS_END_OF_ROUND 00:30:23Z  <- previous_clock
    #   post R3 3:24 STATUS_FINAL        00:30:54Z  <- se sello ESTE
    #   post R3 1:36 STATUS_FINAL        02:31:19Z  <- el oficial, 2 h despues
    # Los 6 s de deriva son ESPN corrigiendo su propio congelado, no un tiempo
    # oficial: con la igualdad exacta se guardo 3:24 en vez de 1:36 (108 s).
    assert elapsed_end_time("3:24", "Submission", previous_clock="3:18") == "1:36"


def test_one_second_of_drift_is_still_a_frozen_countdown():
    # No fue un accidente de la 15318: la misma deriva, de un solo segundo,
    # ya habia invertido estas tres en eventos anteriores. El valor esperado es
    # el que ufcstats escribio despues, que es la verdad.
    assert elapsed_end_time("4:25", "KO/TKO", previous_clock="4:26") == "0:35"  # 13925
    assert elapsed_end_time("3:10", "Submission", previous_clock="3:09") == "1:50"  # 14231
    assert elapsed_end_time("2:13", "KO/TKO", previous_clock="2:12") == "2:47"  # 12845


def test_late_official_time_is_not_re_inverted():
    # La SEGUNDA muestra 'post' de la 15318, dos horas despues: ESPN ya sirve el
    # transcurrido bueno (1:36) mientras el ultimo 'in' sigue siendo 3:18. La
    # hipotesis del transcurrido queda a 6 s del ultimo 'in' y la del congelado
    # a 102 s, asi que se respeta. Si la ingesta llega tarde, no lo estropea.
    assert elapsed_end_time("1:36", "Submission", previous_clock="3:18") == "1:36"


def test_without_history_nothing_is_written():
    # ANTES esto devolvia "2:43": sin historial se asumia cuenta atras. Se midio
    # el 16-ago-2026 y la suposicion era falsa. Las 12 finalizaciones del evento
    # 1063 que pasaron por esta rama (un solo sondeo a las 19:43Z encontro el
    # cartel ya terminado, 0 muestras 'in') tienen hoy un end_time que coincide
    # con el reloj CRUDO en las 12 y con el invertido en NINGUNA; los errores de
    # la inversion iban de 16 s a 262 s, o sea hasta cuatro minutos y medio.
    #
    # No se devuelve el crudo aunque acertara en esas 12, porque aqui no se
    # puede distinguir "llegamos tarde" (ESPN ya da el transcurrido) de "estamos
    # en directo" (lo daria congelado), y del segundo caso no hay ni un ejemplo
    # medido. Se prefiere el hueco: ufcstats rellena end_time unas horas
    # despues, y NULL se ve, mientras que un 3:24 falso se lee como verdad.
    assert elapsed_end_time("2:17", "KO/TKO", previous_clock=None) is None


# ------------------------------------------- cuando ESPN SI manda el transcurrido


def test_value_that_differs_from_the_frozen_one_is_taken_as_elapsed():
    # Patron Steveson documentado el 19-jul: 2:26 congelado y luego el oficial
    # 2:31.
    #
    # ESTE CASO ES LA BARRERA CONTRA CUALQUIER TOLERANCIA FIJA. Es tentador
    # arreglar la deriva de la 15318 con un "si difiere en menos de 10 s sigue
    # congelado", pero aqui la diferencia es de 5 s y el valor bueno es el
    # oficial: esa regla devolveria 2:29. Lo que decide no es el tamano de la
    # diferencia sino cual de las dos hipotesis queda mas cerca del ultimo
    # 'in': 300-146 = 2:34 esta a 3 s de 2:31, y el congelado 2:26 a 5 s.
    assert elapsed_end_time("2:31", "KO/TKO", previous_clock="2:26") == "2:31"


def test_small_official_time_is_not_mistaken_for_a_countdown():
    # REGRESION de un fallo real cazado en la prueba de humo. Horas despues del
    # evento ESPN ya sirve el oficial, y la 12865 acabo en 1:12 — un valor
    # pequeno y legitimo. Con la regla vieja ("menor o igual que el anterior")
    # se tomaba por cuenta atras y se escribia 3:48. Con la igualdad, no.
    assert elapsed_end_time("1:12", "KO/TKO", previous_clock="3:46") == "1:12"
    assert elapsed_end_time("2:41", "KO/TKO", previous_clock="2:17") == "2:41"


# ------------------------------------------------------------------- decisiones


def test_decision_is_the_full_round():
    # ESPN ya manda 5:00, y es correcto: una decision agota el asalto.
    assert elapsed_end_time("5:00", "Decision", previous_clock="0:13") == "5:00"


def test_decision_with_dash_is_repaired():
    # Las peleas 12871 y 12872 del 1062 guardaron un GUION literal como hora.
    # Una decision siempre agota el asalto, asi que el dato se conoce.
    assert elapsed_end_time("-", "Decision", previous_clock="0:11") == "5:00"
    assert elapsed_end_time(None, "Decision", previous_clock=None) == "5:00"


# ----------------------------------------------------------------- basura y bordes


@pytest.mark.parametrize("clock", ["-", "", None, "Final", "12", ":30"])
def test_unusable_clock_without_a_decision_writes_nothing(clock):
    # NULL es peor que un dato bueno, pero MUCHISIMO mejor que uno inventado:
    # end_time alimenta los segundos de combate (SLpM, duraciones, radar).
    assert elapsed_end_time(clock, "KO/TKO", previous_clock=None) is None


def test_method_unknown_still_converts_the_frozen_countdown():
    # ESPN a veces tarda en dar el metodo; el reloj sigue siendo cuenta atras.
    assert elapsed_end_time("1:00", None, previous_clock="1:00") == "4:00"


def test_zero_remaining_means_the_round_ran_out():
    assert elapsed_end_time("0:00", "KO/TKO", previous_clock="0:00") == "5:00"


def test_clock_longer_than_a_round_is_rejected():
    # 6:12 no es ni transcurrido ni restante de un asalto de 5 minutos.
    assert elapsed_end_time("6:12", "KO/TKO", previous_clock=None) is None


# ------------------------------------------------- limites conocidos del criterio


def test_the_tie_is_only_possible_at_2_30_and_falls_on_the_elapsed_side():
    # El empate solo puede cambiar la respuesta cuando el ultimo 'in' marca
    # 2:30 exacto: ahi 'previous' y '300 - previous' son el mismo numero y no
    # hay forma de distinguir las dos hipotesis con estos tres datos. (Tambien
    # empatan cuando el reloj de 'post' es 2:30, pero entonces las dos dan el
    # mismo valor y da igual cual gane.) El empate se resuelve hacia el
    # transcurrido, igual que hacia el codigo anterior, porque es el lado
    # barato: si nos equivocamos el error queda acotado por la deriva de ESPN
    # (1-6 s medidos), y del otro lado lo estaria por el intervalo de muestreo
    # (~30 s, hasta 60 s de error).
    assert elapsed_end_time("3:00", "KO/TKO", previous_clock="2:30") == "3:00"
    # Con el reloj congelado a 2:30 las dos lecturas coinciden, asi que el
    # empate no puede hacer dano en el unico caso donde de verdad se cruzan.
    assert elapsed_end_time("2:30", "KO/TKO", previous_clock="2:30") == "2:30"


def test_the_ambiguous_band_around_the_midpoint_is_a_known_limitation():
    # FALLO CONOCIDO Y ACOTADO, escrito aqui a proposito para que nadie lo
    # descubra por sorpresa. Cerca de la mitad del asalto (2:30) las dos
    # hipotesis son casi la misma y el criterio puede elegir mal: si la pelea
    # acabo a los 2:40 y el ultimo 'in' se vio a 2:35, se devuelve 2:20.
    # El error maximo en esa franja es |300 - 2E|, unos 60 s con el intervalo
    # real de muestreo, y solo afecta a peleas que acaben entre 2:30 y 3:00.
    # No es arreglable con estos tres datos: haria falta saber si la muestra
    # 'post' venia de un STATUS_FINAL tardio. Se acepta porque el fallo que
    # sustituye invertia el reloj entero (hasta 300 s) en cualquier minuto.
    assert elapsed_end_time("2:40", "KO/TKO", previous_clock="2:35") == "2:20"


# ------------------ [n-19] which sample is the "previous" clock: real series
#
# Fight 22271 (Hooper-Padilla, no contest in R2, 12-dic-2026): UFCStats says
# 1:28 and the live pass published 3:32. `elapsed_end_time` was right; the clock
# it was compared against was not. ESPN closed that bout with a
# STATUS_END_OF_FIGHT sample that still carries state 'in' but ALREADY the
# official elapsed time (1:28), so it counted as "the last clock seen in
# progress", matched the 1:28 of the first 'post' to the second, and the
# official time was inverted as if it were a frozen countdown.
#
# These are the last-round samples ESPN really sent (state, status, period,
# clock, time), up to and including the first 'post'. The real SQL runs on them.

_P, _R, _F, _X = (
    "STATUS_IN_PROGRESS_2", "STATUS_END_OF_ROUND", "STATUS_END_OF_FIGHT", "STATUS_FINAL",
)

REAL_SERIES = {
    22271: [
        ("in", _R, 1, "0:02", "01:19:26"),
        ("in", _P, 2, "4:29", "01:20:26"),
        ("in", _P, 2, "4:29", "01:20:55"),
        ("in", _P, 2, "4:15", "01:21:25"),
        ("in", _P, 2, "3:31", "01:21:54"),  # low blow: the clock stops here
        ("in", _R, 2, "3:31", "01:26:48"),
        ("in", _F, 2, "1:28", "01:28:46"),  # 'in', but already elapsed time
        ("post", _X, 2, "1:28", "01:29:16"),
    ],
    # The other six finishes of UFC 335.
    19243: [
        ("in", _P, 1, "4:34", "04:54:08"),
        ("in", _P, 1, "4:04", "04:54:40"),
        ("post", _X, 1, "4:04", "04:55:11"),
    ],
    19244: [
        ("in", _P, 2, "2:46", "04:25:07"),
        ("in", _R, 2, "2:31", "04:25:37"),
        ("post", _X, 2, "2:31", "04:26:09"),
    ],
    21458: [
        ("in", _P, 1, "2:59", "02:29:34"),
        ("in", _R, 1, "2:29", "02:30:02"),
        ("post", _X, 1, "2:29", "02:31:01"),
    ],
    22272: [
        ("in", _P, 2, "4:11", "00:44:34"),
        ("in", _P, 2, "3:38", "00:45:02"),
        ("post", _X, 2, "3:38", "00:45:31"),
    ],
    19933: [
        ("in", _P, 1, "1:57", "00:15:10"),
        ("in", _P, 1, "1:26", "00:15:37"),
        ("post", _X, 1, "1:26", "00:16:06"),
    ],
    21843: [
        ("in", _P, 2, "3:23", "23:52:29"),
        ("in", _P, 2, "2:52", "23:52:56"),
        ("post", _X, 2, "2:52", "23:53:49"),
    ],
    # END_OF_FIGHT does not always bring the elapsed time: here it repeats the
    # countdown frozen by the END_OF_ROUND before it. Steveson (12-jul-2026,
    # ESPN 401868927, official 2:31) is the pattern in the docstring of
    # elapsed_end_time; 21249 is from 5-dic-2026 (official 0:44).
    401868927: [
        ("in", _P, 1, "3:28", "00:12:58"),
        ("in", _R, 1, "2:26", "00:15:01"),
        ("in", _F, 1, "2:26", "00:17:04"),
        ("post", _X, 1, "2:31", "00:19:07"),
    ],
    21249: [
        ("in", _R, 2, "4:15", "19:06:38"),
        ("in", _F, 2, "4:15", "19:10:07"),
        ("post", _X, 2, "0:44", "19:10:51"),
    ],
    # The correction on top of END_OF_ROUND that the docstring measures: that
    # sample must keep counting as a running clock.
    15318: [
        ("in", _R, 3, "3:18", "00:28:52"),
        ("in", _R, 3, "3:18", "00:30:23"),
        ("post", _X, 3, "3:24", "00:30:54"),
    ],
}


class _SamplesCursor:
    """psycopg2-like cursor over SQLite: the only changes are %s and ~."""

    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, sql, params=()):
        self._cursor.execute(sql.replace("%s", "?").replace(" ~ ", " REGEXP "), tuple(params))

    def fetchone(self):
        return self._cursor.fetchone()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _SamplesConnection:
    def __init__(self, fight_id, samples):
        self._db = sqlite3.connect(":memory:")
        self._db.create_function(
            "REGEXP", 2, lambda pattern, value: value is not None and bool(re.search(pattern, value))
        )
        self._db.execute(
            "CREATE TABLE live_fight_stat_samples (fight_id INTEGER, state TEXT,"
            " status_name TEXT, period INTEGER, display_clock TEXT, sampled_at TEXT)"
        )
        # sampled_at only orders the series; the index keeps the real order.
        self._db.executemany(
            "INSERT INTO live_fight_stat_samples VALUES (?, ?, ?, ?, ?, ?)",
            [
                (fight_id, state, status, period, clock, f"{i:03d} {time}")
                for i, (state, status, period, clock, time) in enumerate(samples)
            ],
        )

    def cursor(self):
        return _SamplesCursor(self._db.cursor())


def _sealed_by_the_live_pass(fight_id, method):
    """What the first 'post' pass writes: results go BEFORE the live stats, so
    that pass reads the series without its own 'post' sample."""
    *seen, post = REAL_SERIES[fight_id]
    assert post[0] == "post"
    connection = _SamplesConnection(fight_id, seen)
    return elapsed_end_time(post[3], method, last_in_progress_clock(connection, fight_id, post[2]))


def test_end_of_fight_sample_is_not_a_running_clock():
    connection = _SamplesConnection(22271, REAL_SERIES[22271][:-1])
    assert last_in_progress_clock(connection, 22271, 2) == "3:31"


def test_the_no_contest_of_22271_is_sealed_with_the_official_time():
    assert _sealed_by_the_live_pass(22271, "NC") == "1:28"


@pytest.mark.parametrize(
    ("fight_id", "method", "sealed", "official"),
    [
        (19243, "KO/TKO", "0:56", "0:58"),
        (19244, "KO/TKO", "2:29", "2:28"),
        (21458, "KO/TKO", "2:31", "2:31"),
        (22272, "Submission", "1:22", "1:36"),
        (19933, "KO/TKO", "3:34", "3:54"),
        (21843, "Submission", "2:08", "2:20"),
        (401868927, "KO/TKO", "2:31", "2:31"),
        (21249, "KO/TKO", "0:44", "0:44"),
        (15318, "Submission", "1:36", "1:36"),
    ],
)
def test_the_other_real_finishes_keep_the_time_they_had(fight_id, method, sealed, official):
    """Same values the live pass already wrote before [n-19]: the sampling error
    (up to 20 s, the clock ran on after the last sample) is not this bug."""
    assert _sealed_by_the_live_pass(fight_id, method) == sealed
    drift = espn_live_results._clock_seconds(sealed) - espn_live_results._clock_seconds(official)
    assert abs(drift) <= 20


def test_only_an_end_of_fight_sample_means_no_history():
    # Elapsed or frozen? One ambiguous sample cannot tell: leave it to ufcstats.
    connection = _SamplesConnection(1, [("in", _F, 2, "1:28", "01:28:46")])
    assert last_in_progress_clock(connection, 1, 2) is None


def test_a_sample_without_a_fine_status_still_counts():
    # status_name is nullable: a plain <> would drop the row (NULL is not true).
    connection = _SamplesConnection(1, [("in", None, 2, "3:31", "01:21:54")])
    assert last_in_progress_clock(connection, 1, 2) == "3:31"


# A finish so early in the round that no running clock of that round was ever
# sampled. The last clock of the round BEFORE says nothing about it.
_NO_CLOCK_OF_THE_LAST_ROUND = [
    ("in", _P, 1, "0:12", "01:00:00"),
    ("in", _R, 1, "-", "01:00:30"),
]


@pytest.mark.parametrize("end_of_fight", ["4:40", "0:20", None])
@pytest.mark.parametrize("post", ["4:40", "0:20"])
def test_the_clock_of_a_previous_round_is_never_the_reference(end_of_fight, post):
    """Real time 0:20. Compared with R1's 0:12, a frozen 4:40 read as elapsed and
    was sealed as it came. Nothing is written: ufcstats fills it."""
    samples = list(_NO_CLOCK_OF_THE_LAST_ROUND)
    if end_of_fight:
        samples.append(("in", _F, 2, end_of_fight, "01:02:00"))
    previous = last_in_progress_clock(_SamplesConnection(1, samples), 1, 2)
    assert previous is None
    assert elapsed_end_time(post, "KO/TKO", previous) is None


def test_21249_without_its_end_of_round_sample_is_left_to_ufcstats():
    """Its only running clock of R2 was that END_OF_ROUND sample (official 0:44)."""
    series = [("in", _P, 1, "0:16", "19:04:00"), *REAL_SERIES[21249][1:-1]]
    previous = last_in_progress_clock(_SamplesConnection(21249, series), 21249, 2)
    assert elapsed_end_time("4:15", "KO/TKO", previous) is None
    assert elapsed_end_time("0:44", "KO/TKO", previous) is None


def test_without_the_final_round_there_is_no_reference_clock():
    connection = _SamplesConnection(1, [("in", _P, 2, "3:31", "01:21:54")])
    assert last_in_progress_clock(connection, 1, None) is None


def test_the_winner_branch_asks_for_the_clock_of_the_final_round(monkeypatch):
    """Same wiring as the no-contest branch below, for a bout with a winner."""
    written = []
    monkeypatch.setattr(
        espn_live_results, "fill_fight_result", lambda _conn, *args: written.append(args) or True
    )
    monkeypatch.setattr(espn_live_results, "_resolve_bout", lambda *_a: (501, 502, 1))
    fight = LiveFight(
        competition_id="n19-early", red_espn_id="1", blue_espn_id="2",
        red_name="A", blue_name="B", winner_espn_id="1",
        completed=True, state="post", method="KO/TKO", end_round=2, end_time="4:40",
        status_name="STATUS_FINAL", status_detail="Final",
    )
    espn_live_results._process_fight(
        _SamplesConnection(1, _NO_CLOCK_OF_THE_LAST_ROUND), 5, fight, {}, {}, Counter(),
        dry_run=False,
    )
    assert written == [(1, 501, "KO/TKO", 2, None)]


def test_the_no_contest_branch_writes_the_official_time(monkeypatch):
    """The whole path of 22271, from the scoreboard row to fill_fight_result."""
    written = []
    monkeypatch.setattr(
        espn_live_results, "fill_fight_result", lambda _conn, *args: written.append(args) or True
    )
    monkeypatch.setattr(
        espn_live_results,
        "fetch_competition_status",
        lambda *_a: {"type": {"completed": True}, "result": {"name": "no-contest"}},
    )
    espn_live_results.forget_winnerless_outcomes()
    fight = LiveFight(
        competition_id="n19-22271", red_espn_id="1", blue_espn_id="2",
        red_name="Chase Hooper", blue_name="Padilla", winner_espn_id=None,
        completed=True, state="post", method=None, end_round=2, end_time="1:28",
        status_name="STATUS_FINAL", status_detail="Final",
    )
    counts: Counter = Counter()
    try:
        espn_live_results._process_winnerless_fight(
            _SamplesConnection(22271, REAL_SERIES[22271][:-1]), fight, 22271, counts,
            dry_run=False, status_session=object(), event_espn_id="1",
        )
    finally:
        espn_live_results.forget_winnerless_outcomes()
    assert written == [(22271, None, "NC", 2, "1:28")]
    assert counts["fights_nc_written"] == 1
