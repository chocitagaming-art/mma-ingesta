"""La alarma del propio despertador (sola-3): quien avisa si el reloj se para.

El Worker de Cloudflare lanza el centinela cada hora. Si se para (llave caducada,
Worker borrado), todo vuelve al reloj de GitHub sin que nada falle. El monitor lo
mira desde fuera. Aqui se prueba la decision, sin red.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from scripts.vigilar_despertador import (
    CADUCA_LLAVE,
    CENTINELA,
    NO_COMPROBADO,
    PARADO,
    RAIZ,
    RENOVAR,
    cambios,
    estrenado,
    revisar,
)

AHORA = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def _cada_hora(ultimo_hace: timedelta, cuantos: int = 24) -> list[datetime]:
    """Dispatches del centinela, del mas nuevo al mas viejo, uno por hora."""
    return [AHORA - ultimo_hace - timedelta(hours=i) for i in range(cuantos)]


# ------------------------------------------------------------- parado o no


def test_hace_56_min_esta_bien():
    assert revisar(_cada_hora(timedelta(minutes=56)), AHORA) == {}


def test_hace_3h01_esta_parado():
    avisos = revisar(_cada_hora(timedelta(hours=3, minutes=1)), AHORA)
    assert list(avisos) == [PARADO]
    assert "2026-12-20 08:59 UTC" in avisos[PARADO]


def test_hace_2h59_aun_no():
    assert revisar(_cada_hora(timedelta(hours=2, minutes=59)), AHORA) == {}


def test_parado_desde_hace_dias_sigue_avisando():
    assert PARADO in revisar(_cada_hora(timedelta(days=5)), AHORA)


def test_api_no_contesta_es_no_comprobado_nunca_parado():
    assert list(revisar(None, AHORA)) == [NO_COMPROBADO]


def test_un_lanzamiento_a_mano_cuenta_como_latido():
    """ACEPTADO: un dispatch de una persona es tambien `workflow_dispatch` y lo
    firma la misma cuenta. Tapa un despertador parado como mucho 3 h."""
    runs = [AHORA - timedelta(hours=1), *_cada_hora(timedelta(hours=9))]
    assert revisar(runs, AHORA) == {}


# ------------------------------------------ callado hasta que el Worker salga


def test_sin_ninguno_todavia_no_vigila():
    assert revisar([], AHORA) == {}


def test_los_lanzamientos_a_mano_de_antes_no_lo_estrenan():
    """Los 7 dispatches que habia el 14-dic-2026, todos de una persona."""
    a_mano = [
        "2026-12-12T17:05:20", "2026-10-17T16:07:11", "2026-08-17T19:03:43",
        "2026-08-17T19:02:10", "2026-08-01T20:50:04", "2026-07-26T13:21:02",
        "2026-07-26T13:17:25",
    ]
    runs = [datetime.fromisoformat(d).replace(tzinfo=timezone.utc) for d in a_mano]
    assert not estrenado(runs)
    assert revisar(runs, AHORA) == {}


def test_tres_seguidos_a_una_hora_lo_estrenan():
    assert not estrenado(_cada_hora(timedelta(), cuantos=2))
    assert estrenado(_cada_hora(timedelta(), cuantos=3))


# ------------------------------------------------------- la llave que caduca


def _a_dias_de_caducar(dias: int) -> datetime:
    return datetime.combine(
        CADUCA_LLAVE - timedelta(days=dias), datetime.min.time(), timezone.utc
    )


def test_faltan_13_dias_pide_renovar_la_llave():
    ahora = _a_dias_de_caducar(13)
    avisos = revisar([ahora - timedelta(hours=i) for i in range(9)], ahora)
    assert list(avisos) == [RENOVAR]
    assert "13" in avisos[RENOVAR]


@pytest.mark.parametrize("dias, avisa", [(15, False), (14, True), (0, True), (-2, True)])
def test_el_aviso_de_la_llave_empieza_14_dias_antes(dias, avisa):
    assert (RENOVAR in revisar([], _a_dias_de_caducar(dias))) is avisa


# ------------------------------------------------------ abrir y cerrar avisos


def test_abre_una_vez_y_no_repite():
    avisos = {PARADO: "cuerpo"}
    assert cambios(avisos, {}) == ([PARADO], [])
    assert cambios(avisos, {PARADO: 7}) == ([], [])


def test_cierra_al_volver():
    assert cambios({}, {PARADO: 7}) == ([], [7])


def test_el_de_la_llave_no_tapa_el_de_parado():
    """Un Issue por problema: GitHub manda correo al ABRIR, no al comentar."""
    avisos = {PARADO: "a", RENOVAR: "b"}
    assert cambios(avisos, {RENOVAR: 7}) == ([PARADO], [])


def test_si_no_se_pudo_comprobar_ni_abre_ni_cierra_el_de_parado():
    assert cambios({NO_COMPROBADO: "x"}, {PARADO: 7}) == ([], [])
    assert cambios({NO_COMPROBADO: "x"}, {}) == ([], [])


# ------------------------------------------------------------- en el monitor


def test_el_monitor_lo_ejecuta_sin_instalar_nada():
    """El monitor no instala dependencias: solo biblioteca estandar (-S deja
    fuera site-packages)."""
    subprocess.run(
        [sys.executable, "-S", str(RAIZ / "scripts" / "vigilar_despertador.py"), "--help"],
        check=True, capture_output=True,
    )


def test_el_monitor_lo_cablea():
    flujo = RAIZ / ".github" / "workflows"
    assert (flujo / CENTINELA).is_file()
    datos = yaml.safe_load((flujo / "monitor.yml").read_text(encoding="utf-8"))
    assert datos["permissions"]["actions"] == "read"
    entrada = datos[True]["workflow_dispatch"]["inputs"]["test_despertador"]
    assert entrada["default"] is False
    pasos = datos["jobs"]["check"]["steps"]
    nombres = [p.get("name") for p in pasos]
    # Detras de la web: un checkout caido no puede dejar la web sin vigilar, ni
    # una web caida dejar el despertador sin mirar.
    web = nombres.index("Gestionar Issue de alerta")
    despues = pasos[web + 1:]
    assert len(despues) == 2
    assert all("!cancelled()" in p["if"] for p in despues)
    assert "scripts/vigilar_despertador.py" in despues[1]["run"]
