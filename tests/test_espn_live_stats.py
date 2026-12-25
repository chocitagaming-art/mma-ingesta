"""T3-A fase B: stats en vivo por pelea (espn_live_stats + live_fight_stats).

Fixtures recortadas de payloads REALES capturados durante UFC 329
(11-jul-2026, scripts/capture_live_samples.py): la core API de statistics
(splits.categories[].stats[]) con la pelea Durden vs Costa en curso, y el
scoreboard con el estado fino (STATUS_END_OF_ROUND / period / displayClock).
Sin red y sin BD real (fakedb + session falsa).

Contrato: la fila viva se PISA en cada pasada (dato vivo, la última lectura
gana) salvo stats NULL entrante (conserva el último JSON conocido); las
peleas con total final guardado (state='post' con stats) no se re-piden; y
nada de esto escribe en fights/fight_stats.
"""


from src.scrapers.espn_live_results import parse_scoreboard, process_events
from src.scrapers.espn_live_stats import (
    STAT_KEY_MAP,
    collect_fight_stats,
    parse_stat_values,
)
from src.scrapers.repositories.live_stats import (
    RESEAL_AFTER_HOURS,
    delete_live_fight_stat_samples,
    delete_live_fight_stats,
    get_final_stats_fight_ids,
    insert_live_fight_stat_sample,
    prune_live_fight_stats,
    upsert_live_fight_stats,
)

# ------------------------------------------------------------------ fixtures

# Recorte del payload real comp-401883599-stats-5074121 (Costa, R2 en curso):
# los nombres/formatos son EXACTAMENTE los de la core API (timeInControl en
# segundos: 61.0 == "1:01"; submissions = intentos).
STATS_PAYLOAD = {
    "splits": {
        "id": "0",
        "name": "All Splits",
        "categories": [
            {
                "name": "general",
                "stats": [
                    {"name": "knockDowns", "value": 0.0, "displayValue": "0"},
                    {"name": "totalStrikesAttempted", "value": 52.0, "displayValue": "52"},
                    {"name": "totalStrikesLanded", "value": 23.0, "displayValue": "23"},
                    {"name": "sigStrikesAttempted", "value": 47.0, "displayValue": "47"},
                    {"name": "sigStrikesLanded", "value": 18.0, "displayValue": "18"},
                    {"name": "takedownsAttempted", "value": 0.0, "displayValue": "0"},
                    {"name": "takedownsLanded", "value": 0.0, "displayValue": "0"},
                    {"name": "submissions", "value": 2.0, "displayValue": "2"},
                    {"name": "timeInControl", "value": 61.0, "displayValue": "1:01"},
                    # Desglose posición×objetivo: el panel (como el de ESPN)
                    # lo muestra SUMADO por objetivo (distancia+clinch+suelo).
                    {"name": "sigDistanceHeadStrikesLanded", "value": 9.0, "displayValue": "9"},
                    {"name": "sigDistanceHeadStrikesAttempted", "value": 30.0, "displayValue": "30"},
                    {"name": "sigClinchHeadStrikesLanded", "value": 2.0, "displayValue": "2"},
                    {"name": "sigClinchHeadStrikesAttempted", "value": 3.0, "displayValue": "3"},
                    {"name": "sigGroundHeadStrikesLanded", "value": 4.0, "displayValue": "4"},
                    {"name": "sigGroundHeadStrikesAttempted", "value": 3.0, "displayValue": "3"},
                    {"name": "sigDistanceBodyStrikesLanded", "value": 2.0, "displayValue": "2"},
                    {"name": "sigDistanceBodyStrikesAttempted", "value": 4.0, "displayValue": "4"},
                    {"name": "sigDistanceLegStrikesLanded", "value": 1.0, "displayValue": "1"},
                    {"name": "sigDistanceLegStrikesAttempted", "value": 4.0, "displayValue": "4"},
                    # Métrica que NO almacenamos: debe ignorarse sin ruido.
                    {"name": "slamRate", "value": 0.0, "displayValue": "0"},
                ],
            }
        ],
    }
}

EXPECTED_COMPACT = {
    "kd": 0, "tsa": 52, "tsl": 23, "ssa": 47, "ssl": 18,
    "tda": 0, "tdl": 0, "sub": 2, "ctrl": 61,
    # Sumas por objetivo (head 9+2+4 / 30+3+3; body y leg solo distancia).
    "hl": 15, "ha": 36, "bl": 2, "ba": 4, "ll": 1, "la": 4,
}


class _FakeResponse:
    def __init__(self, payload, ok=True):
        self._payload = payload
        self.ok = ok

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeSession:
    """Session falsa: devuelve payloads por athlete_id y registra las URLs."""

    def __init__(self, by_athlete):
        self.by_athlete = by_athlete
        self.requested = []

    def get(self, url, timeout=None, params=None):
        self.requested.append(url)
        for athlete_id, payload in self.by_athlete.items():
            if f"/competitors/{athlete_id}/statistics" in url:
                return _FakeResponse(payload)
        return _FakeResponse(None, ok=False)


# ------------------------------------------------------------------- parsing


def test_parse_stat_values_extracts_the_compact_subset():
    assert parse_stat_values(STATS_PAYLOAD) == EXPECTED_COMPACT


def test_parse_stat_values_is_defensive():
    assert parse_stat_values(None) is None
    assert parse_stat_values({}) is None
    assert parse_stat_values({"splits": {}}) is None
    assert parse_stat_values({"splits": {"categories": []}}) is None
    # Valores no numéricos se saltan; si no queda nada usable -> None.
    broken = {"splits": {"categories": [{"stats": [{"name": "knockDowns", "value": "x"}]}]}}
    assert parse_stat_values(broken) is None


def test_fetch_competition_status_never_raises(monkeypatch):
    """El plan B del método solo puede añadir dato, nunca tumbar la pasada.

    Corre DENTRO del bucle que graba la velada, así que cualquier tropiezo del
    leaf tiene que devolver None y seguir. Los cuatro que se pueden dar: la red
    se cae, ESPN devuelve un 4xx/5xx, el cuerpo no es JSON, y el cuerpo es JSON
    pero no un objeto.
    """
    import requests

    from src.scrapers.espn_live_stats import fetch_competition_status

    class _Boom:
        def get(self, url, timeout=None, params=None):
            raise requests.RequestException("sin red")

    class _Sirve:
        def __init__(self, payload, ok=True):
            self.payload, self.ok_flag = payload, ok

        def get(self, url, timeout=None, params=None):
            return _FakeResponse(self.payload, ok=self.ok_flag)

    assert fetch_competition_status(_Boom(), "600060493", "401887543") is None
    assert fetch_competition_status(_Sirve(None, ok=False), "600060493", "401887543") is None
    assert fetch_competition_status(_Sirve(ValueError("no es json")), "6", "4") is None
    assert fetch_competition_status(_Sirve(["lista"]), "6", "4") is None
    # Y el camino bueno sí devuelve el objeto tal cual.
    vivo = {"type": {"name": "STATUS_FINAL"}, "result": {"name": "submission"}}
    assert fetch_competition_status(_Sirve(vivo), "6", "4") == vivo


def test_stat_key_map_matches_the_app_contract():
    # Las claves compactas que la web mapea (mma-app live-stats): no renombrar
    # sin tocar ambos lados. Las derivadas hl/ha/bl/ba/ll/la salen de
    # _TARGET_SUM_KEYS (desglose por objetivo estilo ESPN).
    assert set(STAT_KEY_MAP.values()) == {
        "kd", "tsl", "tsa", "ssl", "ssa", "tdl", "tda", "sub", "ctrl"
    }
    from src.scrapers.espn_live_stats import _TARGET_SUM_KEYS

    assert set(_TARGET_SUM_KEYS.keys()) == {"hl", "ha", "bl", "ba", "ll", "la"}


def test_collect_fight_stats_keys_by_our_fighter_ids():
    session = _FakeSession({"4686725": STATS_PAYLOAD, "5074121": STATS_PAYLOAD})
    stats = collect_fight_stats(
        session, "600059148", "401883599",
        [("4686725", 201), ("5074121", 202)],
    )
    assert set(stats.keys()) == {"201", "202"}
    assert stats["201"] == EXPECTED_COMPACT
    # URL de la core API con event/comp/athlete correctos.
    assert any(
        "events/600059148/competitions/401883599/competitors/4686725/statistics" in url
        for url in session.requested
    )


def test_collect_fight_stats_partial_and_empty_sides():
    # Solo un lado servido -> solo esa clave; ninguno -> None (el UPSERT
    # conserva el último JSON conocido vía COALESCE).
    session = _FakeSession({"4686725": STATS_PAYLOAD})
    stats = collect_fight_stats(
        session, "600059148", "401883599", [("4686725", 201), ("5074121", 202)]
    )
    assert set(stats.keys()) == {"201"}
    none_session = _FakeSession({})
    assert collect_fight_stats(
        none_session, "600059148", "401883599", [("4686725", 201), (None, 202)]
    ) is None


# --------------------------------------------------------------- repositorio


def test_upsert_live_fight_stats_merges_per_side_and_sticky_post(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [])
    upsert_live_fight_stats(
        conn, 11, "in", "STATUS_END_OF_ROUND", "End R2", 2, "2:37",
        {"201": EXPECTED_COMPACT},
    )
    sql, params = conn.cursors[0].executed[0]
    flat = " ".join(sql.split())
    assert "INSERT INTO live_fight_stats" in flat
    assert "ON CONFLICT (fight_id) DO UPDATE" in flat
    # Dato VIVO: la última lectura pisa asalto/reloj...
    assert "period = EXCLUDED.period" in flat
    # ...pero 'post' es pegajoso (no retrocede a 'in' con un escritor rezagado).
    assert "WHEN live_fight_stats.state = 'post' THEN 'post'" in flat
    # Merge por lado: un fetch parcial actualiza su clave sin borrar al rival;
    # NULL entrante deja intacto lo guardado (hallazgos 2 y 4).
    assert (
        "stats = COALESCE(live_fight_stats.stats, '{}'::jsonb) "
        "|| COALESCE(EXCLUDED.stats, '{}'::jsonb)" in flat
    )
    # is_final monotónica: una vez sellado, no se desella.
    assert "is_final = live_fight_stats.is_final OR EXCLUDED.is_final" in flat
    # Sello INMUTABLE: una fila ya final no se puede pisar (ni stats ni reloj)
    # por un escritor solapado rezagado (re-revisión del hallazgo 4).
    assert "WHERE NOT live_fight_stats.is_final" in flat
    assert params[0] == 11 and params[1] == "in"
    assert '"ctrl": 61' in params[6]
    assert params[7] is False  # 'in' nunca sella


def test_upsert_live_fight_stats_null_stats_only_write_the_pause(fakedb):
    # Without figures nothing of either fighter is written, but "pause" always
    # is: null erases the one of the previous pass [n-20].
    conn = fakedb.Connection(lambda sql, params=None: [])
    upsert_live_fight_stats(conn, 11, "in", None, "Walkouts", 0, "-", None)
    _, params = conn.cursors[0].executed[0]
    assert params[6] == '{"pause": null}'
    assert params[7] is False


def test_upsert_live_fight_stats_seals_with_is_final(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [])
    upsert_live_fight_stats(
        conn, 11, "post", "STATUS_FINAL", "Final", 3, "5:00",
        {"201": EXPECTED_COMPACT, "202": EXPECTED_COMPACT}, is_final=True,
    )
    _, params = conn.cursors[0].executed[0]
    assert params[1] == "post" and params[7] is True


def test_upsert_live_fight_stats_abre_la_puerta_al_re_sellado(fakedb):
    """El sello es inmutable MIENTRAS está fresco, no para siempre.

    Sin esta segunda condición el arreglo del re-sellado no serviría de nada:
    el bucle volvería a pedir la pelea a ESPN, recibiría los números corregidos
    y el `WHERE NOT is_final` tiraría la escritura a la basura en silencio.
    Las dos mitades tienen que ir juntas.
    """
    conn = fakedb.Connection(lambda sql, params=None: [])
    upsert_live_fight_stats(
        conn, 11, "post", "STATUS_FINAL", "Final", 3, "5:00",
        {"201": EXPECTED_COMPACT}, is_final=True, reseal_after_hours=2,
    )
    sql, params = conn.cursors[0].executed[0]
    flat = " ".join(sql.split())

    # Sigue protegiendo el dato de un escritor solapado rezagado...
    assert "WHERE NOT live_fight_stats.is_final" in flat
    # ...y admite la corrección en frío pasada la ventana.
    assert "OR live_fight_stats.updated_at < NOW() - make_interval(hours => %s)" in flat
    assert params[8] == 2


def test_las_dos_mitades_del_re_sellado_usan_la_misma_ventana(fakedb):
    """Si alguien cambia una y no la otra, el re-sellado se rompe en silencio.

    Con la ventana del lector más corta que la del escritor, el bucle re-pide
    la pelea y la escritura se descarta: gasto de HTTP sin ningún efecto, y
    ningún test rojo. Este fichero fija que el valor por defecto es uno solo.
    """
    lector = fakedb.Connection(lambda sql, params=None: [])
    get_final_stats_fight_ids(lector, [11])

    escritor = fakedb.Connection(lambda sql, params=None: [])
    upsert_live_fight_stats(
        escritor, 11, "post", "STATUS_FINAL", "Final", 3, "5:00", None, is_final=True,
    )

    assert lector.cursors[0].executed[0][1][1] == RESEAL_AFTER_HOURS
    assert escritor.cursors[0].executed[0][1][8] == RESEAL_AFTER_HOURS


def test_get_final_stats_fight_ids_only_sealed_finals(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [(11,), (13,)])
    assert get_final_stats_fight_ids(conn, [11, 12, 13]) == {11, 13}
    sql, params = conn.cursors[0].executed[0]
    flat = " ".join(sql.split())
    # Solo is_final cuenta como final: una 'post' sin sellar se reintenta.
    assert "is_final = true" in flat
    assert "stats IS NOT NULL" not in flat
    assert params == ([11, 12, 13], RESEAL_AFTER_HOURS)
    assert get_final_stats_fight_ids(conn, []) == set()


def test_get_final_stats_fight_ids_deja_pasar_los_sellos_viejos(fakedb):
    """Re-sellado: un sello VIEJO ya no cuenta como final, y la pelea se re-pide.

    Es el arreglo del 9-ago. El bucle sella el total segundos después de la
    campana y ESPN sigue corrigiendo sus números después: comparado con el acta
    de ufcstats, el evento 1063 (leído en frío, horas más tarde) acierta 28/28,
    mientras que los eventos con el bucle denso se quedan en 12/24. El dato de
    ESPN es bueno; lo congelábamos demasiado pronto.
    """
    conn = fakedb.Connection(lambda sql, params=None: [])
    get_final_stats_fight_ids(conn, [11], reseal_after_hours=2)
    sql, params = conn.cursors[0].executed[0]
    flat = " ".join(sql.split())

    assert "updated_at >= NOW() - make_interval(hours => %s)" in flat, (
        "sin la ventana de frescura, una pelea sellada no se re-pide JAMÁS"
    )
    assert params == ([11], 2)


def test_prune_live_fight_stats_deletes_by_age(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [])
    prune_live_fight_stats(conn, older_than_hours=48)
    sql, params = conn.cursors[0].executed[0]
    assert "DELETE FROM live_fight_stats" in sql
    assert params == (48,)


def test_delete_live_fight_stats_by_fight_id(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [])
    delete_live_fight_stats(conn, 11)
    sql, params = conn.cursors[0].executed[0]
    assert "DELETE FROM live_fight_stats WHERE fight_id = %s" in " ".join(sql.split())
    assert params == (11,)


# ------------------------------------------------------- cableado del bucle


def _scoreboard_with_one_live_fight():
    """Evento con 1 pelea en curso (End R2) y 1 terminada, ids reales."""
    return {
        "events": [
            {
                "id": "600059148",
                "name": "UFC 329: McGregor vs. Holloway 2",
                "date": "2026-07-11T21:00Z",
                "competitions": [
                    {
                        "id": "401883599",
                        "competitors": [
                            {"id": "4686725", "winner": False,
                             "athlete": {"displayName": "Cody Durden"}},
                            {"id": "5074121", "winner": False,
                             "athlete": {"displayName": "Alessandro Costa"}},
                        ],
                        "status": {
                            "clock": 157.0, "displayClock": "2:37", "period": 2,
                            "type": {"name": "STATUS_END_OF_ROUND", "state": "in",
                                     "completed": False, "description": "End of Round",
                                     "detail": "End R2", "shortDetail": "End R2"},
                        },
                        "details": [],
                    },
                    {
                        "id": "401883600",
                        "competitors": [
                            {"id": "3155424", "winner": True,
                             "athlete": {"displayName": "Winner Person"}},
                            {"id": "3155425", "winner": False,
                             "athlete": {"displayName": "Loser Person"}},
                        ],
                        "status": {
                            "clock": 0.0, "displayClock": "2:19", "period": 2,
                            "type": {"name": "STATUS_FINAL", "state": "post",
                                     "completed": True, "description": "Final",
                                     "detail": "Final", "shortDetail": "Final"},
                        },
                        "details": [{"id": "1", "type": {"id": "9", "text": "Unofficial Winner Submission"}}],
                    },
                ],
            }
        ]
    }


ESPN_TO_DB = {"4686725": 201, "5074121": 202, "3155424": 203, "3155425": 204}
FIGHT_ID_BY_PAIR = {frozenset({201, 202}): 11, frozenset({203, 204}): 12}


def _responder(final_ids_rows):
    def responder(sql, params=None):
        flat = " ".join(sql.split())
        if flat.startswith("SELECT id, name, nickname"):
            return [
                (db_id, name, None, None, None, None, None, None, None)
                for db_id, name in [
                    (201, "Cody Durden"), (202, "Alessandro Costa"),
                    (203, "Winner Person"), (204, "Loser Person"),
                ]
            ]
        if "FROM fighters WHERE source" in flat:
            db_id = ESPN_TO_DB.get(params[1])
            return [(db_id,)] if db_id else []
        if flat.startswith("SELECT id FROM events"):
            return [(5,)]
        if "FROM fights WHERE event_id" in flat:
            pair = frozenset({params[1], params[2]})
            fight_id = FIGHT_ID_BY_PAIR.get(pair)
            return [(fight_id,)] if fight_id else []
        if "FROM live_fight_stats" in flat:
            return final_ids_rows
        if flat.startswith("UPDATE fights"):
            return [(1,)]
        return []

    return responder


def test_process_events_writes_live_rows_for_in_and_post(fakedb):
    conn = fakedb.Connection(_responder(final_ids_rows=[]))
    session = _FakeSession({aid: STATS_PAYLOAD for aid in ESPN_TO_DB})
    events = parse_scoreboard(_scoreboard_with_one_live_fight())
    counts = process_events(conn, events, promotion_id=1, dry_run=False, stats_session=session)
    # Resultado de la terminada + 2 filas vivas (in + post).
    assert counts["fights_updated"] == 1
    assert counts["live_stats_written"] == 2
    inserts = [
        (" ".join(sql.split()), params)
        for cur in conn.cursors
        for sql, params in cur.executed
        if "INSERT INTO live_fight_stats" in sql
    ]
    assert len(inserts) == 2
    by_fight = {params[0]: params for _, params in inserts}
    assert by_fight[11][1] == "in" and by_fight[11][3] == "End R2" and by_fight[11][4] == 2
    assert by_fight[12][1] == "post"
    # La 'in' nunca sella; la 'post' con ambos lados frescos SÍ (is_final).
    assert by_fight[11][7] is False
    assert by_fight[12][7] is True
    # Stats con claves = NUESTROS fighter ids.
    assert '"201"' in by_fight[11][6] and '"202"' in by_fight[11][6]
    assert conn.commits >= 1


def test_post_fight_not_sealed_when_a_side_fetch_fails(fakedb):
    # En la pasada de cierre falla el GET de un lado -> stats parciales -> la
    # pelea NO se sella (is_final=False) y se reintentará (hallazgos 1/2).
    conn = fakedb.Connection(_responder(final_ids_rows=[]))
    # La sesión solo sirve al ganador de la pelea terminada (203); su rival 204
    # falla -> collect devuelve {"203": ...}, parcial.
    session = _FakeSession({"3155424": STATS_PAYLOAD})
    events = parse_scoreboard(_scoreboard_with_one_live_fight())
    process_events(conn, events, promotion_id=1, dry_run=False, stats_session=session)
    inserts = {
        params[0]: params
        for cur in conn.cursors
        for sql, params in cur.executed
        if "INSERT INTO live_fight_stats" in sql
    }
    # fight 12 (post) llegó parcial -> no sellada; el merge conserva al rival.
    assert inserts[12][1] == "post"
    assert inserts[12][7] is False


def _scoreboard_with_cancelled_fight():
    board = _scoreboard_with_one_live_fight()
    # La pelea terminada (12) pasa a cancelada: state='post', completed=False,
    # STATUS_CANCELED (taxonomía de ESPN para un scratch a mitad de evento).
    cancelled = board["events"][0]["competitions"][1]
    cancelled["status"]["type"] = {
        "name": "STATUS_CANCELED", "state": "post", "completed": False,
        "description": "Canceled", "detail": "Canceled", "shortDetail": "Canceled",
    }
    cancelled["details"] = []
    cancelled["competitors"][0]["winner"] = False
    return board


def test_cancelled_fight_is_deleted_and_skipped(fakedb):
    # La 12 aparece cancelada: no se pide ni se sella; se borra su fila viva.
    conn = fakedb.Connection(_responder(final_ids_rows=[]))
    session = _FakeSession({aid: STATS_PAYLOAD for aid in ESPN_TO_DB})
    events = parse_scoreboard(_scoreboard_with_cancelled_fight())
    counts = process_events(conn, events, promotion_id=1, dry_run=False, stats_session=session)
    assert counts["live_stats_cancelled"] == 1
    # Solo se escribe la fila viva de la 11 (en curso); la 12 no.
    inserts = [
        params for cur in conn.cursors for sql, params in cur.executed
        if "INSERT INTO live_fight_stats" in sql
    ]
    assert {p[0] for p in inserts} == {11}
    # Y se emite el DELETE de la fila de la 12.
    deletes = [
        params for cur in conn.cursors for sql, params in cur.executed
        if "DELETE FROM live_fight_stats WHERE fight_id" in " ".join(sql.split())
    ]
    assert (12,) in deletes
    # No se pidieron stats de la cancelada a ESPN.
    assert not any(
        "/competitors/3155424/statistics" in url or "/competitors/3155425/statistics" in url
        for url in session.requested
    )


def test_process_events_skips_fights_with_final_stats(fakedb):
    # La pelea 12 ya tiene su total final guardado -> no se re-pide ni re-escribe.
    conn = fakedb.Connection(_responder(final_ids_rows=[(12,)]))
    session = _FakeSession({aid: STATS_PAYLOAD for aid in ESPN_TO_DB})
    events = parse_scoreboard(_scoreboard_with_one_live_fight())
    counts = process_events(conn, events, promotion_id=1, dry_run=False, stats_session=session)
    assert counts["live_stats_written"] == 1
    assert counts["live_stats_skipped_final"] == 1
    assert not any(
        "/competitors/3155424/statistics" in url or "/competitors/3155425/statistics" in url
        for url in session.requested
    )


def test_process_events_dry_run_writes_no_live_rows(fakedb):
    conn = fakedb.Connection(_responder(final_ids_rows=[]))
    session = _FakeSession({aid: STATS_PAYLOAD for aid in ESPN_TO_DB})
    events = parse_scoreboard(_scoreboard_with_one_live_fight())
    counts = process_events(conn, events, promotion_id=1, dry_run=True, stats_session=session)
    assert counts["live_stats_written"] == 2
    assert fakedb.mutating_statements(conn) == []
    assert conn.commits == 0


def test_process_events_without_session_behaves_like_before(fakedb):
    # Compat: sin stats_session (tests antiguos, llamadas legacy) no hay ni
    # fetch ni fila viva — el módulo se comporta exactamente como la fase A.
    conn = fakedb.Connection(_responder(final_ids_rows=[]))
    events = parse_scoreboard(_scoreboard_with_one_live_fight())
    counts = process_events(conn, events, promotion_id=1, dry_run=False)
    assert counts["live_stats_written"] == 0
    assert not any(
        "INSERT INTO live_fight_stats" in sql
        for cur in conn.cursors
        for sql, params in cur.executed
    )


def test_parse_scoreboard_carries_fine_status():
    events = parse_scoreboard(_scoreboard_with_one_live_fight())
    live = events[0].fights[0]
    assert live.status_name == "STATUS_END_OF_ROUND"
    assert live.status_detail == "End R2"
    assert (live.end_round, live.end_time) == (2, "2:37")


# ------------------------------------- timeline del directo (migración 024)


def test_insert_live_fight_stat_sample_copies_merged_row(fakedb):
    # La muestra se copia de la fila viva YA FUSIONADA (misma transacción que
    # el upsert) con las guardas EN SQL: sin stats o en walkouts (period 0) no
    # hay fila, y una última muestra idéntica dedupea (el cron de respaldo
    # live-results solapado con el bucle no duplica).
    conn = fakedb.Connection(lambda sql, params=None: [("inserted",)])
    written = insert_live_fight_stat_sample(conn, 11)
    assert written == 1
    sql, params = conn.cursors[0].executed[0]
    flat = " ".join(sql.split())
    assert "INSERT INTO live_fight_stat_samples" in flat
    assert "FROM live_fight_stats WHERE fight_id = %s ) lfs" in flat
    assert "lfs.stats IS NOT NULL" in flat
    # El merge del upsert convierte NULL||NULL en '{}': tampoco es muestra.
    assert "lfs.stats <> '{}'::jsonb" in flat
    assert "COALESCE(lfs.period, 0) >= 1" in flat
    assert "NOT EXISTS" in flat and "LIMIT 1" in flat
    assert "IS NOT DISTINCT FROM" in flat
    # Hora REAL del insert, no transaction_timestamp (NOW()): la transacción
    # por evento abarca los GETs a ESPN y un escritor solapado lento
    # estamparía timestamps retroactivos que desordenan la serie.
    assert "clock_timestamp()" in flat
    assert "NOW()" not in flat
    assert params == (11, 11)


def test_sample_dedup_compares_status_name_so_the_bell_is_kept(fakedb):
    # codex-c1: the bell (STATUS_END_OF_ROUND) often arrives with the same
    # clock and stats as the last STATUS_IN_PROGRESS sample. If the dedup
    # ignores status_name, the bell sample is dropped and mma-app's 20-min
    # judges cap never starts counting.
    # The captured SQL is EXECUTED (in SQLite, same pattern as
    # test_scheduled_rounds): matching its text alone would stay green with
    # the condition commented out or written backwards (codex review).
    import sqlite3

    conn = fakedb.Connection(lambda sql, params=None: [("inserted",)])
    insert_live_fight_stat_sample(conn, 11)
    sql, params = conn.cursors[0].executed[0]
    # Only the Postgres-only bits change; everything else runs as written.
    # These polls carry neither cards nor pause, so there is nothing to strip
    # (that half runs in test_live_cards_and_pause_sql.py).
    lite_sql = sql.replace("stats - ARRAY['judges', 'pause'] AS stats", "stats")
    lite_sql = lite_sql.replace("'{}'::jsonb", "'{}'").replace("%s", "?")
    assert "::" not in lite_sql and "%s" not in lite_sql and "ARRAY" not in lite_sql

    db = sqlite3.connect(":memory:")
    ticks = iter(range(1, 1000))
    db.create_function("clock_timestamp", 0, lambda: next(ticks))
    columns = "fight_id, state, status_name, status_detail, period, display_clock, stats"
    db.execute(f"CREATE TABLE live_fight_stats ({columns})")
    db.execute(
        "CREATE TABLE live_fight_stat_samples "
        f"(id INTEGER PRIMARY KEY AUTOINCREMENT, {columns}, sampled_at)"
    )

    stats = '{"red": {"ssl": 16}, "blue": {"ssl": 10}}'
    polls = [
        ("in", "STATUS_IN_PROGRESS", "R3 0:01", 3, "0:01"),
        ("in", "STATUS_IN_PROGRESS", "R3 0:01", 3, "0:01"),  # same poll again
        ("in", "STATUS_END_OF_ROUND", "End R3", 3, "0:01"),  # the bell
        ("in", "STATUS_END_OF_ROUND", "End R3", 3, "0:01"),  # break
        ("in", "STATUS_END_OF_ROUND", "End R3", 3, "0:01"),  # break
        ("post", "STATUS_FINAL", "Final", 3, "0:01"),
        ("post", "STATUS_FINAL", "Final", 3, "0:01"),
    ]
    written = []
    for state, status_name, detail, period, clock in polls:
        db.execute("DELETE FROM live_fight_stats")
        db.execute(
            "INSERT INTO live_fight_stats VALUES (?, ?, ?, ?, ?, ?, ?)",
            (11, state, status_name, detail, period, clock, stats),
        )
        written.append(db.execute(lite_sql, params).rowcount)

    assert written == [1, 0, 1, 0, 0, 1, 0]
    kept = [r[0] for r in db.execute("SELECT status_name FROM live_fight_stat_samples ORDER BY id")]
    assert kept == ["STATUS_IN_PROGRESS", "STATUS_END_OF_ROUND", "STATUS_FINAL"]


def test_delete_live_fight_stat_samples_by_fight_id(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [])
    delete_live_fight_stat_samples(conn, 11)
    sql, params = conn.cursors[0].executed[0]
    assert "DELETE FROM live_fight_stat_samples WHERE fight_id = %s" in " ".join(sql.split())
    assert params == (11,)


def _ordered_statements(conn):
    """(sql_normalizado, params) en orden global de ejecución (cursor por
    execute, así que el orden de conn.cursors ES el orden de ejecución)."""
    return [
        (" ".join(sql.split()), params)
        for cur in conn.cursors
        for sql, params in cur.executed
    ]


def test_process_events_appends_a_sample_after_each_upsert(fakedb):
    conn = fakedb.Connection(_responder(final_ids_rows=[]))
    session = _FakeSession({aid: STATS_PAYLOAD for aid in ESPN_TO_DB})
    events = parse_scoreboard(_scoreboard_with_one_live_fight())
    process_events(conn, events, promotion_id=1, dry_run=False, stats_session=session)
    statements = _ordered_statements(conn)
    samples = [
        (i, params) for i, (sql, params) in enumerate(statements)
        if "INSERT INTO live_fight_stat_samples" in sql
    ]
    upserts = {
        params[0]: i for i, (sql, params) in enumerate(statements)
        if "INSERT INTO live_fight_stats " in sql
    }
    # Una muestra por fila viva escrita (in Y post), SIEMPRE tras su upsert:
    # copia el snapshot recién fusionado de esa misma pasada.
    assert [params for _, params in samples] == [(11, 11), (12, 12)]
    for i, params in samples:
        assert i > upserts[params[0]]


def test_sealed_fight_gets_no_more_samples(fakedb):
    # La 12 ya está sellada (is_final): ni upsert ni muestra nueva — la serie
    # termina en la muestra 'post' de la pasada del sellado.
    conn = fakedb.Connection(_responder(final_ids_rows=[(12,)]))
    session = _FakeSession({aid: STATS_PAYLOAD for aid in ESPN_TO_DB})
    events = parse_scoreboard(_scoreboard_with_one_live_fight())
    process_events(conn, events, promotion_id=1, dry_run=False, stats_session=session)
    samples = [
        params for sql, params in _ordered_statements(conn)
        if "INSERT INTO live_fight_stat_samples" in sql
    ]
    assert samples == [(11, 11)]


def test_cancelled_fight_deletes_its_sample_series_too(fakedb):
    # Cancelada a mitad de evento: se borra la fila viva Y su serie de
    # muestras (mismo criterio que delete_live_fight_stats).
    conn = fakedb.Connection(_responder(final_ids_rows=[]))
    session = _FakeSession({aid: STATS_PAYLOAD for aid in ESPN_TO_DB})
    events = parse_scoreboard(_scoreboard_with_cancelled_fight())
    process_events(conn, events, promotion_id=1, dry_run=False, stats_session=session)
    deletes = [
        params for sql, params in _ordered_statements(conn)
        if "DELETE FROM live_fight_stat_samples WHERE fight_id" in sql
    ]
    assert (12,) in deletes


def _scoreboard_with_suspended_fight():
    board = _scoreboard_with_one_live_fight()
    suspended = board["events"][0]["competitions"][1]
    suspended["status"]["type"] = {
        "name": "STATUS_SUSPENDED", "state": "post", "completed": False,
        "description": "Suspended", "detail": "Suspended", "shortDetail": "Susp",
    }
    suspended["details"] = []
    suspended["competitors"][0]["winner"] = False
    return board


def test_suspended_fight_keeps_its_sample_series(fakedb):
    # Suspensión = interrupción REANUDABLE: el snapshot se borra (autorrepara)
    # pero la serie histórica NO — borrarla amputaría la película para siempre.
    conn = fakedb.Connection(_responder(final_ids_rows=[]))
    session = _FakeSession({aid: STATS_PAYLOAD for aid in ESPN_TO_DB})
    events = parse_scoreboard(_scoreboard_with_suspended_fight())
    counts = process_events(conn, events, promotion_id=1, dry_run=False, stats_session=session)
    assert counts["live_stats_cancelled"] == 1
    statements = _ordered_statements(conn)
    snapshot_deletes = [
        params for sql, params in statements
        if "DELETE FROM live_fight_stats WHERE fight_id" in sql
    ]
    series_deletes = [
        params for sql, params in statements
        if "DELETE FROM live_fight_stat_samples WHERE fight_id" in sql
    ]
    assert (12,) in snapshot_deletes
    assert series_deletes == []


def test_dry_run_writes_no_samples(fakedb):
    conn = fakedb.Connection(_responder(final_ids_rows=[]))
    session = _FakeSession({aid: STATS_PAYLOAD for aid in ESPN_TO_DB})
    events = parse_scoreboard(_scoreboard_with_one_live_fight())
    process_events(conn, events, promotion_id=1, dry_run=True, stats_session=session)
    # Se afirma sobre las sentencias que ESCRIBEN, no sobre cualquier mención de
    # la tabla: un dry-run sí LEE la serie (last_in_progress_clock, para saber si
    # el reloj de ESPN es cuenta atrás), y debe seguir haciéndolo — es lo que
    # permite ver en el log qué habría escrito. Lo que no puede es insertar.
    assert not any(
        "live_fight_stat_samples" in sql for sql in fakedb.mutating_statements(conn)
    )
