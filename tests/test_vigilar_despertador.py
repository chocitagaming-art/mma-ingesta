"""La alarma del propio despertador (sola-3): quien avisa si el reloj se para.

El Worker de Cloudflare lanza el centinela cada hora. Si se para (llave caducada,
Worker borrado), todo vuelve al reloj de GitHub sin que nada falle. El monitor lo
mira desde fuera. Aqui se prueba la decision, sin red.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from scripts import vigilar_despertador as vd
from scripts.vigilar_despertador import (
    CADUCA_LLAVE,
    CENTINELA,
    DESPLEGADO,
    ENSAYO,
    NO_COMPROBADO,
    PARADO,
    RAIZ,
    RENOVAR,
    VIGILANTE,
    cambios,
    revisar,
)

AHORA = datetime(2026, 12, 20, 12, 30, tzinfo=timezone.utc)
HACE_DIAS = AHORA - timedelta(days=3)


def _cada_hora(minuto: int, hasta: datetime, cuantos: int = 24) -> list[datetime]:
    """Lanzamientos a ese minuto, uno por hora, el ultimo no despues de `hasta`."""
    ultimo = hasta.replace(minute=minuto, second=56)
    if ultimo > hasta:
        ultimo -= timedelta(hours=1)
    return [ultimo - timedelta(hours=i) for i in range(cuantos)]


def _lanzados(centinela: datetime = AHORA, vigilante: datetime = AHORA) -> dict:
    """Lo que devuelve GitHub si el Worker lanzo cada uno hasta esa hora."""
    return {
        CENTINELA: _cada_hora(0, centinela),
        VIGILANTE: _cada_hora(40, vigilante),
    }


# ------------------------------------------------------------- parado o no


def test_los_dos_a_su_hora_esta_bien():
    assert revisar(_lanzados(), AHORA, HACE_DIAS) == {}


def test_el_centinela_parado_no_lo_tapa_el_vigilante():
    avisos = revisar(
        _lanzados(centinela=AHORA - timedelta(hours=3)), AHORA, HACE_DIAS
    )
    assert list(avisos) == [PARADO[CENTINELA]]
    assert "2026-12-20 09:00 UTC" in avisos[PARADO[CENTINELA]]


def test_el_vigilante_parado_no_lo_tapa_el_centinela():
    avisos = revisar(
        _lanzados(vigilante=AHORA - timedelta(hours=3)), AHORA, HACE_DIAS
    )
    assert list(avisos) == [PARADO[VIGILANTE]]


def test_parado_desde_hace_dias_sigue_avisando():
    avisos = revisar(
        _lanzados(AHORA - timedelta(days=2), AHORA - timedelta(days=2)), AHORA, HACE_DIAS
    )
    assert list(avisos) == [PARADO[CENTINELA], PARADO[VIGILANTE]]


@pytest.mark.parametrize("hace, parado", [(179, False), (181, True)])
def test_el_limite_son_3_h(hace, parado):
    ahora = datetime(2026, 12, 20, 12, 5, tzinfo=timezone.utc) + timedelta(minutes=hace)
    runs = {CENTINELA: [ahora - timedelta(minutes=hace)], VIGILANTE: _cada_hora(40, ahora)}
    assert (PARADO[CENTINELA] in revisar(runs, ahora, HACE_DIAS)) is parado


# ------------------------------------------------ desde cuando se vigila


NADIE = {CENTINELA: [], VIGILANTE: []}


@pytest.mark.parametrize("desplegado", [None, AHORA + timedelta(hours=1)])
def test_sin_desplegar_no_vigila(desplegado):
    assert revisar(NADIE, AHORA, desplegado) == {}
    assert revisar({CENTINELA: None, VIGILANTE: None}, AHORA, desplegado) == {}


def test_un_despliegue_que_nunca_funciona_avisa_a_las_3_h():
    """Con la regla vieja (tres lanzamientos seguidos) esto no avisaba NUNCA."""
    assert revisar(NADIE, AHORA, AHORA - timedelta(hours=2, minutes=59)) == {}
    avisos = revisar(NADIE, AHORA, AHORA - timedelta(hours=3, minutes=1))
    assert list(avisos) == [PARADO[CENTINELA], PARADO[VIGILANTE]]


def test_lo_lanzado_antes_de_desplegar_no_cuenta_en_contra():
    """Recien desplegado, el ultimo lanzamiento puede ser de hace meses."""
    viejos = _lanzados(AHORA - timedelta(days=60), AHORA - timedelta(days=60))
    assert revisar(viejos, AHORA, AHORA - timedelta(hours=1)) == {}


def test_la_fecha_de_despliegue_lleva_zona_horaria():
    """La pone una persona a mano: sin zona, la resta revienta en el monitor."""
    assert DESPLEGADO is None or DESPLEGADO.tzinfo is not None


# --------------------------------------------- los lanzados a mano no cuentan


@pytest.mark.parametrize("minuto", [10, 20, 39, 40, 59])
def test_un_centinela_a_mano_no_tapa_la_parada(minuto):
    runs = _lanzados(centinela=AHORA - timedelta(hours=9))
    runs[CENTINELA].insert(0, (AHORA - timedelta(hours=1)).replace(minute=minuto))
    assert PARADO[CENTINELA] in revisar(runs, AHORA, HACE_DIAS)


@pytest.mark.parametrize("minuto", [0, 20, 39, 50])
def test_un_vigilante_a_mano_no_tapa_la_parada(minuto):
    runs = _lanzados(vigilante=AHORA - timedelta(hours=9))
    runs[VIGILANTE].insert(0, (AHORA - timedelta(hours=1)).replace(minute=minuto))
    assert PARADO[VIGILANTE] in revisar(runs, AHORA, HACE_DIAS)


# ------------------------------------------------------- no se pudo comprobar


def test_api_no_contesta_es_no_comprobado_nunca_parado():
    avisos = revisar({CENTINELA: None, VIGILANTE: None}, AHORA, HACE_DIAS)
    assert list(avisos) == [NO_COMPROBADO]
    assert "no se ha podido comprobar" in NO_COMPROBADO


def test_si_solo_falla_uno_el_otro_se_mira_igual():
    runs = {CENTINELA: None, VIGILANTE: _cada_hora(40, AHORA - timedelta(hours=9))}
    avisos = revisar(runs, AHORA, HACE_DIAS)
    assert set(avisos) == {NO_COMPROBADO, PARADO[VIGILANTE]}


# ------------------------------------------------- el consejo tiene que ser verdad


def test_el_consejo_dice_cuando_sirve_lanzarlo_a_mano():
    """El centinela solo mira 5 h por delante: lanzado por la manana no hace nada."""
    avisos = revisar(NADIE, AHORA, HACE_DIAS)
    texto = avisos[PARADO[CENTINELA]]
    flujo = yaml.safe_load(
        (RAIZ / ".github" / "workflows" / CENTINELA).read_text(encoding="utf-8")
    )
    horas = flujo[True]["workflow_dispatch"]["inputs"]["lookahead_hours"]["default"]
    assert f"menos de {horas} h" in texto
    assert f"gh workflow run {CENTINELA} -R chocitagaming-art/mma-ingesta" in texto
    assert f"gh workflow run {VIGILANTE} -R chocitagaming-art/mma-ingesta" in avisos[PARADO[VIGILANTE]]


# ------------------------------------------------------- la llave que caduca


def _a_dias_de_caducar(dias: int) -> datetime:
    return datetime.combine(
        CADUCA_LLAVE - timedelta(days=dias), datetime.min.time(), timezone.utc
    )


def test_faltan_13_dias_pide_renovar_la_llave():
    ahora = _a_dias_de_caducar(13)
    avisos = revisar(_lanzados(ahora, ahora), ahora, ahora - timedelta(days=3))
    assert list(avisos) == [RENOVAR]
    assert "13" in avisos[RENOVAR]


@pytest.mark.parametrize("dias, avisa", [(15, False), (14, True), (0, True), (-2, True)])
def test_el_aviso_de_la_llave_empieza_14_dias_antes(dias, avisa):
    assert (RENOVAR in revisar(NADIE, _a_dias_de_caducar(dias), None)) is avisa


# ------------------------------------------------------ abrir y cerrar avisos


CENTINELA_PARADO = PARADO[CENTINELA]


def test_abre_una_vez_y_no_repite():
    avisos = {CENTINELA_PARADO: "cuerpo"}
    assert cambios(avisos, {}) == ([CENTINELA_PARADO], [])
    assert cambios(avisos, {CENTINELA_PARADO: 7}) == ([], [])


def test_cierra_al_volver():
    assert cambios({}, {CENTINELA_PARADO: 7, NO_COMPROBADO: 8, ENSAYO: 9}) == ([], [7, 8, 9])


def test_el_de_la_llave_no_tapa_el_de_parado():
    """Un Issue por problema: GitHub manda correo al ABRIR, no al comentar."""
    avisos = {CENTINELA_PARADO: "a", RENOVAR: "b"}
    assert cambios(avisos, {RENOVAR: 7}) == ([CENTINELA_PARADO], [])


def test_si_no_se_pudo_comprobar_abre_el_suyo_y_no_cierra_los_de_parado():
    abiertos = {CENTINELA_PARADO: 7, PARADO[VIGILANTE]: 8}
    assert cambios({NO_COMPROBADO: "x"}, abiertos) == ([NO_COMPROBADO], [])


def test_solo_cierra_titulos_suyos():
    ajenos = {"Cambiar el Worker de cuenta": 5, CENTINELA_PARADO + " (a mano)": 6}
    assert cambios({}, ajenos) == ([], [])


# ---------------------------------------- de punta a punta, con un `gh` de mentira


class _Gh:
    """Contesta como `gh` y apunta los Issues que se abren y se cierran."""

    def __init__(self, runs: dict, abiertos: dict[str, int]):
        self.runs, self.abiertos = runs, abiertos
        self.titulo = lambda _d: "Live sentinel (arranca el directo solo)"
        self.creados: dict[str, str] = {}
        self.cerrados: list[int] = []

    def __call__(self, *args: str) -> str:
        if args[0] == "api":
            (workflow,) = [w for w in (CENTINELA, VIGILANTE) if w in args[1]]
            if self.runs[workflow] is None:
                raise subprocess.CalledProcessError(1, "gh", stderr="HTTP 502")
            return json.dumps({"workflow_runs": [
                {"created_at": f"{d:%Y-%m-%dT%H:%M:%SZ}", "display_title": self.titulo(d)}
                for d in self.runs[workflow]
            ]})
        if args[:2] == ("issue", "list"):
            return json.dumps([{"title": t, "number": n} for t, n in self.abiertos.items()])
        if args[:2] == ("issue", "create"):
            self.creados[args[args.index("--title") + 1]] = args[args.index("--body") + 1]
            return "https://github.com/x/y/issues/1"
        if args[:2] == ("issue", "close"):
            self.cerrados.append(int(args[2]))
        return ""


def _pasada(
    monkeypatch, runs, abiertos=None, *args, desplegado=HACE_DIAS, titulo=None
) -> tuple[_Gh, int]:
    gh = _Gh(runs, abiertos or {})
    if titulo:
        gh.titulo = titulo

    class Reloj(datetime):
        @classmethod
        def now(cls, tz=None):
            return AHORA

    monkeypatch.setattr(vd, "_gh", gh)
    monkeypatch.setattr(vd, "datetime", Reloj)
    monkeypatch.setattr(vd, "DESPLEGADO", desplegado)
    monkeypatch.setattr(vd.time, "sleep", lambda _s: None)
    monkeypatch.setenv("REPO", "x/y")
    monkeypatch.setattr(sys, "argv", ["vigilar_despertador.py", *args])
    try:
        vd.main()
    except SystemExit as e:
        return gh, e.code
    return gh, 0


def test_la_api_caida_abre_su_propio_aviso_y_sale_en_rojo(monkeypatch):
    gh, codigo = _pasada(
        monkeypatch, {CENTINELA: None, VIGILANTE: None}, {CENTINELA_PARADO: 7}
    )
    assert list(gh.creados) == [NO_COMPROBADO]
    assert "parado" in gh.creados[NO_COMPROBADO]  # dice que NO significa eso
    assert gh.cerrados == []
    assert codigo == 1


def test_el_ensayo_abre_el_suyo_y_no_toca_los_de_verdad(monkeypatch):
    sano = _lanzados()
    gh, codigo = _pasada(monkeypatch, sano, {CENTINELA_PARADO: 7, RENOVAR: 8}, "--fingir-parado")
    assert list(gh.creados) == [ENSAYO]
    assert gh.cerrados == []
    assert codigo == 1


def test_un_ensayo_del_centinela_no_cuenta_como_latido(monkeypatch):
    """Lanzado a las y cinco cae en los minutos del Worker, pero el titulo lo
    delata: ni cierra el aviso de verdad ni lo retrasa."""
    ensayo = AHORA.replace(minute=5)
    runs = _lanzados(centinela=AHORA - timedelta(hours=9))
    runs[CENTINELA].insert(0, ensayo)
    gh, codigo = _pasada(
        monkeypatch, runs, {CENTINELA_PARADO: 7},
        titulo=lambda d: "[ENSAYO] Live sentinel" if d == ensayo else "Live sentinel",
    )
    assert gh.cerrados == []
    assert codigo == 1


def test_un_ensayo_abierto_no_tapa_la_parada_de_verdad(monkeypatch):
    parado = _lanzados(centinela=AHORA - timedelta(hours=9))
    gh, _ = _pasada(monkeypatch, parado, {ENSAYO: 9})
    assert list(gh.creados) == [CENTINELA_PARADO]
    assert gh.cerrados == [9]


def test_el_ensayo_vale_tambien_antes_de_desplegar(monkeypatch):
    gh, _ = _pasada(monkeypatch, NADIE, {}, "--fingir-parado", desplegado=None)
    assert list(gh.creados) == [ENSAYO]


def test_sin_desplegar_una_pasada_normal_no_abre_nada(monkeypatch):
    gh, codigo = _pasada(monkeypatch, {CENTINELA: None, VIGILANTE: None}, desplegado=None)
    assert (gh.creados, gh.cerrados, codigo) == ({}, [], 0)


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
