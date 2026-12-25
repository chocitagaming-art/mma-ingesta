"""Cuando se cierra un evento de ufc.com, y cuando NO se escribe [n-1] [n-4].

LO QUE PASO (velada 1105, 5-dic-2026, y el Issue #155):

  1. EL FANTASMA. El evento 1102 «UFC: TBD vs. TBD» (11-dic) entro desde el
     listado de ufc.com con slug 'ufc-176' y og:title «UFC» a secas: un slug de
     evento NUMERADO cuyo titulo no lleva su numero. Se borro a mano. Ahora se
     rechaza antes de escribir: WARNING + `events_rejected`, que pone el cron en
     rojo, y no cuenta como "sigue en el listado" (si contara, la base lo
     tendria congelado en 'upcoming' para siempre).
  2. LA VELADA QUE NO SE CIERRA. `_complete_dropped_upcoming` solo cierra lo que
     ha DESAPARECIDO del listado, y ufc.com sigue listando la velada del sabado
     el domingo (la 1105 seguia 'upcoming' el 6-dic, con el estelar resuelto).
     Ahora hay cierre por RESULTADO: fecha pasada y estelar con winner_id o
     method. No depende de que el listado este entero.
  3. LA REAPERTURA. `upsert_event_meta` escribia status='upcoming' a todo lo que
     ufc.com listara, asi que un cierre se deshacia en el mismo pase. Ahora un
     'completed' con fecha pasada no se reabre.
  4. EL FUTURO QUE SE ESFUMA. Un evento futuro que sale del listado COMPLETO no
     se borra ni se cierra: WARNING + `upcoming_vanished`.

Como en test_upcoming_card_guard_loop.py, aqui no se abre ningun socket: la
base es un modelo en memoria que contesta a las SQL del bucle como lo haria
Postgres, y aplica cada guarda SOLO si la SQL la trae. Asi, con el codigo de
antes, los tests se ponen rojos por el motivo de verdad.
"""

from __future__ import annotations

import logging
from collections import Counter
from types import SimpleNamespace

import psycopg2
import pytest
import requests
from bs4 import BeautifulSoup

from src.scrapers import upcoming_events as ue

LOGGER_NAME = "src.scrapers.upcoming_events"
URL_FICTICIA = "postgresql://nadie@ninguna-parte/base-en-memoria"


# ------------------------------------------------------ ufc.com, en linea


def _listado(*slugs: str) -> str:
    tarjetas = "".join(
        f"""
        <div class="c-card-event--result">
          <div class="c-card-event--result__logo"><a href="/event/{slug}"></a></div>
          <h3 class="c-card-event--result__headline">Silva vs Wang</h3>
        </div>
        """
        for slug in slugs
    )
    return f'<html><body><div id="events-list-upcoming">{tarjetas}</div></body></html>'


def _ficha(slug: str, n_combates: int, titulo: str | None = None) -> str:
    """La ficha de un evento; `titulo` es el og:title (por defecto, el del slug)."""
    if titulo is None:
        titulo = (
            slug.upper().replace("-", " ") + " | UFC"
        )  # "ufc-335" -> "UFC 335 | UFC"
    tarjetas = "".join(
        f"""
        <div class="c-listing-fight" data-fmid="{slug}-{i}">
          <div class="c-listing-fight__corner-name--red">Rojo {i}</div>
          <div class="c-listing-fight__corner-name--blue">Azul {i}</div>
        </div>
        """
        for i in range(1, n_combates + 1)
    )
    return (
        f'<html><head><meta property="og:title" content="{titulo}"></head>'
        f"<body>{tarjetas}</body></html>"
    )


# ------------------------------------------------------ la base, en memoria


class Base:
    """Eventos (con fecha pasada o futura) y combates (con o sin resultado).

    Responder del `fakedb` de conftest.py, cuyo `rowcount` es `len(resultado)`.
    Cada guarda se aplica SOLO si la SQL la trae, como haria Postgres.
    """

    def __init__(self) -> None:
        self.eventos: dict[int, dict] = {}
        self.combates: dict[int, dict] = {}
        self.eventos_escritos: list[str] = []
        self._ids = iter(range(50_000, 60_000))

    def evento(
        self,
        event_id: int,
        slug: str,
        *,
        pasado: bool,
        n_combates: int = 0,
        status: str = "upcoming",
        estelar_resuelto: bool = False,
    ) -> None:
        self.eventos[event_id] = {
            "source": "ufc.com",
            "source_id": slug,
            "status": status,
            "pasado": pasado,
        }
        for i in range(1, n_combates + 1):
            resuelto = estelar_resuelto and i == 1
            self.combates[next(self._ids)] = {
                "event_id": event_id,
                "source": "ufc.com",
                "source_id": f"{slug}-{i}",
                "orden": i,
                "status": None,
                "winner_id": 6271 if resuelto else None,
                "method": "Decision" if resuelto else None,
            }

    def status(self, event_id: int) -> str:
        return self.eventos[event_id]["status"]

    def _id(self, source: str, slug: str) -> int | None:
        return next(
            (
                i
                for i, e in self.eventos.items()
                if (e["source"], e["source_id"]) == (source, slug)
            ),
            None,
        )

    def _vivos(self, event_id, source) -> list[int]:
        return [
            i
            for i, c in self.combates.items()
            if c["event_id"] == event_id
            and c["source"] == source
            and c["winner_id"] is None
            and c["method"] is None
            and c["status"] != "cancelled"
        ]

    def _estelar_resuelto(self, event_id: int) -> bool:
        activos = sorted(
            (
                c
                for c in self.combates.values()
                if c["event_id"] == event_id and c["status"] != "cancelled"
            ),
            key=lambda c: c["orden"],
        )
        return bool(activos) and (
            activos[0]["winner_id"] is not None or activos[0]["method"] is not None
        )

    def __call__(self, sql, params=None):
        plano = " ".join(sql.split())
        # _complete_dropped_upcoming: la lista de 'upcoming' (con si es futuro).
        if plano.startswith("SELECT id, source_id") and "FROM events" in plano:
            con_futuro = "CURRENT_DATE" in plano.split("FROM events")[0]
            return [
                (i, e["source_id"], not e["pasado"])
                if con_futuro
                else (i, e["source_id"])
                for i, e in self.eventos.items()
                if e["source"] == params[0] and e["status"] == "upcoming"
            ]
        if plano.startswith("UPDATE events SET status = 'completed' WHERE id = %s"):
            evento = self.eventos[params[0]]
            if "event_date < CURRENT_DATE" in plano and not evento["pasado"]:
                return []
            evento["status"] = "completed"
            return [(params[0],)]
        # El cierre por resultado.
        if plano.startswith("UPDATE events e SET status = 'completed'"):
            cerrados = [
                i
                for i, e in self.eventos.items()
                if e["source"] == params[0]
                and e["status"] == "upcoming"
                and e["pasado"]
                and self._estelar_resuelto(i)
            ]
            for i in cerrados:
                self.eventos[i]["status"] = "completed"
            return [(i,) for i in cerrados]
        if plano.startswith("SELECT COUNT(*) FROM fights"):
            source, slug, source_de_los_combates = params
            event_id = self._id(source, slug)
            return [
                (len(self._vivos(event_id, source_de_los_combates)) if event_id else 0,)
            ]
        # upsert_event_meta
        if plano.startswith("SELECT id FROM events"):
            event_id = self._id(*params)
            return [(event_id,)] if event_id else []
        if plano.startswith("UPDATE events SET name = %s"):
            evento = self.eventos[params[-1]]
            no_reabre = (
                "WHEN status = 'completed' AND event_date < CURRENT_DATE" in plano
            )
            if not (no_reabre and evento["status"] == "completed" and evento["pasado"]):
                evento["status"] = params[5]
            self.eventos_escritos.append(evento["source_id"])
            return []
        if plano.startswith("INSERT INTO events"):
            event_id = next(self._ids)
            self.eventos[event_id] = {
                "source": params[11],
                "source_id": params[12],
                "status": params[5],
                "pasado": False,
            }
            self.eventos_escritos.append(params[12])
            return [(event_id,)]
        # _write_event_bouts ([i5]: las filas de la cartelera; aqui ningun fmid
        # se mueve, asi que solo se mira la clave)
        if plano.startswith("SELECT id, event_id, source_id"):
            source, event_id, claves = params
            return [
                (i, c["event_id"], c["source_id"], None, None,
                 f"Rojo {c['orden']}", f"Azul {c['orden']}",
                 c["status"] == "cancelled",
                 c["winner_id"] is not None or c["method"] is not None)
                for i, c in self.combates.items()
                if c["source"] == source
                and (c["event_id"] == event_id or c["source_id"] in claves)
            ]
        if plano.startswith("INSERT INTO fights"):
            event_id, *_resto, source, source_id, _titulo = params
            for i, c in self.combates.items():
                if (c["source"], c["source_id"]) == (source, source_id):
                    c.update(event_id=event_id, status=None)
                    return [(i,)]
            i = next(self._ids)
            self.combates[i] = {
                "event_id": event_id,
                "source": source,
                "source_id": source_id,
                "orden": int(source_id.rsplit("-", 1)[1]),
                "status": None,
                "winner_id": None,
                "method": None,
            }
            return [(i,)]
        if plano.startswith("UPDATE fights SET status = 'cancelled'"):
            event_id, source, conservados = params
            cancelados = [
                i for i in self._vivos(event_id, source) if i not in conservados
            ]
            for i in cancelados:
                self.combates[i]["status"] = "cancelled"
            return [(i,) for i in cancelados]
        raise AssertionError(f"SQL que el modelo no conoce: {plano[:100]}")


@pytest.fixture
def pase(monkeypatch, fakedb):
    """Un pase del cron de punta a punta: ufc.com en linea y la base en memoria."""

    def _nunca(que: str):
        def _revienta(*args, **kwargs):
            raise AssertionError(f"este test no {que}")

        return _revienta

    monkeypatch.setattr(psycopg2, "connect", _nunca("abre una base de verdad"))
    monkeypatch.setattr(requests.Session, "request", _nunca("sale a la red"))

    def _pase(base: Base, fichas: dict, pagina_2_caida: bool = False):
        conn = fakedb.Connection(base)

        def _connect(url):
            assert url == URL_FICTICIA, "solo se abre la base en memoria"
            return conn

        def _get_soup(session, url, settings):
            if url == ue.EVENTS_URL:
                return BeautifulSoup(_listado(*fichas), "lxml")
            if url.startswith(ue.EVENTS_URL):
                if pagina_2_caida:
                    raise requests.HTTPError("503 Server Error")
                return BeautifulSoup(_listado(), "lxml")
            return BeautifulSoup(fichas[url.rsplit("/event/", 1)[1]], "lxml")

        monkeypatch.setattr(
            ue,
            "get_settings",
            lambda: SimpleNamespace(
                database_url=URL_FICTICIA,
                promotion_id_ufc=1,
                request_delay_seconds=0,
                request_timeout_seconds=1,
            ),
        )
        monkeypatch.setattr(ue, "connect", _connect)
        monkeypatch.setattr(
            ue, "_new_session", lambda: SimpleNamespace(get=lambda *a, **k: None)
        )
        monkeypatch.setattr(ue, "_get_soup", _get_soup)
        monkeypatch.setattr(ue, "get_all_fighters", lambda connection: [])
        return ue.scrape_upcoming_events(), conn

    return _pase


# ------------------------------------------- (a) el slug numerado sin su numero


@pytest.mark.parametrize(
    ("slug", "nombre", "rechazado"),
    [
        ("ufc-176", "UFC: TBD vs. TBD", True),  # el fantasma 1102
        ("ufc-176", None, True),  # sin nombre tampoco vale
        ("ufc-33", "UFC 335: Oliveira vs. Lopes", True),  # 335 no es 33
        ("ufc-335", "UFC 335: Oliveira vs. Lopes", False),
        (
            "ufc-334",
            "Polymarket UFC 334: Gane vs. Hokit",
            False,
        ),  # patrocinador delante
        (
            "ufc-fight-night-december-05-2026",
            "UFC Fight Night: Adesanya vs. Kopylov",
            False,
        ),
        (
            "road-to-ufc-season-5-semifinals",
            "Road To UFC: Maheshate vs. Flowers",
            False,
        ),
    ],
)
def test_slug_numerado_sin_su_numero_en_el_titulo(slug, nombre, rechazado):
    evento = ue.ParsedEvent(
        source_id=slug,
        detail_url="",
        headliner=None,
        event_date=None,
        start_time=None,
        location=None,
        ticket_url=None,
        name=nombre,
        detail_ok=True,
    )
    assert ue._slug_title_mismatch(evento) is rechazado


def test_un_evento_sin_ficha_no_se_juzga_por_el_titulo():
    """Sin detalle no hay titulo: eso lo para `events_skipped_detail`, no esto."""
    evento = ue.ParsedEvent(
        source_id="ufc-176",
        detail_url="",
        headliner=None,
        event_date=None,
        start_time=None,
        location=None,
        ticket_url=None,
        name=None,
        detail_ok=False,
    )
    assert ue._slug_title_mismatch(evento) is False


def test_el_fantasma_no_se_escribe_y_pone_el_rojo(pase, caplog):
    base = Base()
    base.evento(1097, "ufc-335", pasado=False, n_combates=10)
    fichas = {
        "ufc-335": _ficha("ufc-335", 10),
        "ufc-176": _ficha("ufc-176", 0, titulo="UFC"),
    }
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        counts, _ = pase(base, fichas)

    assert counts["events_rejected"] == 1
    assert "ufc-176" not in base.eventos_escritos
    assert base._id("ufc.com", "ufc-176") is None, (
        "el fantasma no debe entrar en la base"
    )
    assert base.eventos_escritos == ["ufc-335"]
    assert counts["events_written"] == 1
    assert "ufc-176" in caplog.text and "UFC 176" in caplog.text


def test_el_fantasma_que_ya_esta_en_la_base_y_vuelve_a_listarse_no_queda_congelado(
    pase,
):
    """Si contara como "sigue en el listado", nunca se cerraria:
    se quedaria congelado en 'upcoming'.

    Con fecha pasada, el cierre por ausencia lo cierra como a cualquier otro.
    """
    base = Base()
    base.evento(1097, "ufc-335", pasado=False, n_combates=10)
    base.evento(1102, "ufc-176", pasado=True, n_combates=0)
    fichas = {
        "ufc-335": _ficha("ufc-335", 10),
        "ufc-176": _ficha("ufc-176", 0, titulo="UFC"),
    }
    counts, _ = pase(base, fichas)

    assert counts["events_rejected"] == 1
    assert base.status(1102) == "completed"
    assert counts["stale_completed"] == 1
    assert "ufc-176" not in base.eventos_escritos


def test_el_fantasma_futuro_que_vuelve_a_listarse_se_avisa_y_no_se_borra(pase, caplog):
    base = Base()
    base.evento(1097, "ufc-335", pasado=False, n_combates=10)
    base.evento(1102, "ufc-176", pasado=False, n_combates=0)
    fichas = {
        "ufc-335": _ficha("ufc-335", 10),
        "ufc-176": _ficha("ufc-176", 0, titulo="UFC"),
    }
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        counts, conn = pase(base, fichas)

    assert counts["events_rejected"] == 1
    assert counts["upcoming_vanished"] == 1
    assert base.status(1102) == "upcoming"  # ni se cierra ni se borra
    assert not any(
        "DELETE" in sql.upper() for cur in conn.cursors for sql, _ in cur.executed
    )
    assert "1102" in caplog.text


# ------------------------------------------- (b) + (c) el cierre por resultado


def _fichas_1105() -> dict:
    return {
        "ufc-fight-night-december-05-2026": _ficha(
            "ufc-fight-night-december-05-2026",
            14,
            titulo="UFC Fight Night | UFC",
        ),
        "ufc-335": _ficha("ufc-335", 10),
    }


def test_la_velada_del_sabado_se_cierra_por_resultado_aunque_siga_listada(pase):
    """LA 1105: el domingo ufc.com la sigue listando y su estelar ya tiene ganador."""
    base = Base()
    base.evento(
        1105,
        "ufc-fight-night-december-05-2026",
        pasado=True,
        n_combates=14,
        estelar_resuelto=True,
    )
    base.evento(1097, "ufc-335", pasado=False, n_combates=10)

    counts, conn = pase(base, _fichas_1105())

    assert base.status(1105) == "completed", "la velada del sabado sigue en Proximos"
    assert counts["completed_by_result"] == 1
    # Se reescribe igual (nombre, horas, cartelera), pero sin reabrirse.
    assert "ufc-fight-night-december-05-2026" in base.eventos_escritos
    assert base.status(1097) == "upcoming"
    assert counts["write_errors"] == 0
    # El cierre va en el mismo commit que el de los desaparecidos.
    assert conn.commits == 1 + 2


def test_el_cierre_por_resultado_no_depende_de_que_el_listado_este_entero(pase):
    """`listing_pages_failed` frena el cierre por AUSENCIA, no el de por resultado."""
    base = Base()
    base.evento(
        1105,
        "ufc-fight-night-december-05-2026",
        pasado=True,
        n_combates=14,
        estelar_resuelto=True,
    )
    counts, _ = pase(base, _fichas_1105(), pagina_2_caida=True)

    assert counts["listing_pages_failed"] == 1
    assert counts["stale_skipped"] == 1
    assert base.status(1105) == "completed"
    assert counts["completed_by_result"] == 1


def test_sin_resultado_en_el_estelar_no_se_cierra(pase):
    """Fecha pasada pero el estelar sin ganador ni metodo: la velada puede seguir."""
    base = Base()
    base.evento(
        1105,
        "ufc-fight-night-december-05-2026",
        pasado=True,
        n_combates=14,
        estelar_resuelto=False,
    )
    counts, _ = pase(base, _fichas_1105())

    assert base.status(1105) == "upcoming"
    assert counts["completed_by_result"] == 0


def test_un_evento_cerrado_y_pasado_no_se_reabre_al_reescribirlo(pase):
    base = Base()
    base.evento(
        1105,
        "ufc-fight-night-december-05-2026",
        pasado=True,
        n_combates=14,
        status="completed",
        estelar_resuelto=True,
    )
    pase(base, _fichas_1105())

    assert "ufc-fight-night-december-05-2026" in base.eventos_escritos
    assert base.status(1105) == "completed"


def test_un_evento_cerrado_por_error_con_fecha_futura_si_se_reabre(pase):
    """El caso de la 1085 (Paris): cerrado siendo futuro. Ese SI debe volver."""
    base = Base()
    base.evento(1097, "ufc-335", pasado=False, n_combates=10, status="completed")
    pase(base, {"ufc-335": _ficha("ufc-335", 10)})

    assert base.status(1097) == "upcoming"


# ------------------------------------------------------ (d) el futuro que se esfuma


def test_un_futuro_que_desaparece_del_listado_completo_se_avisa(pase, caplog):
    base = Base()
    base.evento(1097, "ufc-335", pasado=False, n_combates=10)
    base.evento(1110, "ufc-fight-night-march-06-2027", pasado=False)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        counts, _ = pase(base, {"ufc-335": _ficha("ufc-335", 10)})

    assert counts["upcoming_vanished"] == 1
    assert base.status(1110) == "upcoming"
    assert "ufc-fight-night-march-06-2027" in caplog.text


def test_con_el_listado_incompleto_no_se_avisa_de_desaparecidos(pase):
    """Con una pagina caida, faltar del listado no significa nada."""
    base = Base()
    base.evento(1097, "ufc-335", pasado=False, n_combates=10)
    base.evento(1110, "ufc-fight-night-march-06-2027", pasado=False)
    counts, _ = pase(base, {"ufc-335": _ficha("ufc-335", 10)}, pagina_2_caida=True)

    assert counts["upcoming_vanished"] == 0
    assert base.status(1110) == "upcoming"


def test_los_contadores_nuevos_salen_en_el_resumen():
    resumen = ue._build_summary(
        Counter(events_rejected=1, completed_by_result=2, upcoming_vanished=3)
    )
    assert '"events_rejected": 1' in resumen
    assert '"completed_by_result": 2' in resumen
    assert '"upcoming_vanished": 3' in resumen
