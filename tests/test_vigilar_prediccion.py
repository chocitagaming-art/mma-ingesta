"""Render solo avisa si lleva una hora sin contestar bien (s36).

Hasta diciembre de 2026 el monitor abria el Issue al segundo fallo, 5 s despues
del primero, y casi todos eran parpadeos (429 o 503 sueltos). Aqui se corre el
script entero con reloj, curl y gh de mentira: ni red ni esperas.
"""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

from scripts import vigilar_prediccion as vp
from scripts.vigilar_prediccion import CAIDO, OK, PACIENCIA, SE_RECUPERO, SIGUE, TITULO, Intento, decidir

DIRECCION = "https://servicio-secreto.example"
WEB = "🔴 Monitor: la web tiene problemas"
FLUJO = vp.RAIZ / ".github" / "workflows" / "monitor.yml"


# ------------------------------------------------------------- la decision


@pytest.mark.parametrize("codigos, minutos, estado", [
    (["200"], 0, OK),
    (["429", "200"], 5, SE_RECUPERO),
    (["503", "200"], 61, SE_RECUPERO),  # tarde, pero contesta: no esta caido
    (["503"], 59, SIGUE),
    (["503"], 60, CAIDO),
])
def test_decidir(codigos, minutos, estado):
    intentos = [Intento(c) for c in codigos]
    v = decidir(intentos, ahora=100 + minutos * 60, inicio=100, paciencia=PACIENCIA)
    assert (v.estado, v.minutos, v.codigos) == (estado, minutos, codigos)


# ------------------------- de punta a punta, con reloj, curl y gh de mentira


class _Mundo:
    """Un reloj que solo avanza con las esperas y con lo que tarda cada orden."""

    def __init__(self, respuestas, abiertos=None, tarda=1, gh_falla=(), gh_cuelga=False):
        self.respuestas = list(respuestas)  # la ultima se repite para siempre
        self.abiertos = dict(abiertos or {})
        self.tarda, self.gh_falla, self.gh_cuelga = tarda, gh_falla, gh_cuelga
        self.reloj = 5000.0
        self.curls: list[list[str]] = []
        self.pruebas: list[float] = []  # a que segundo empieza cada intento
        self.esperas: list[float] = []
        self.gh: list[tuple[str, ...]] = []

    def dormir(self, segundos):
        self.esperas.append(segundos)
        self.reloj += segundos

    def run(self, args, **kw):
        if args[0] == "curl":
            return self._curl(args, kw)
        assert args[0] == "gh"
        self.gh.append(tuple(args[1:]))
        if self.gh_cuelga:
            self.reloj += kw["timeout"]
            raise subprocess.TimeoutExpired(args, kw["timeout"])
        if " ".join(args[1:3]) in self.gh_falla:
            raise subprocess.CalledProcessError(1, args, stderr="HTTP 502")
        salida = ""
        if args[1:3] == ["issue", "list"]:
            salida = json.dumps([{"title": t, "number": n} for t, n in self.abiertos.items()])
        return subprocess.CompletedProcess(args, 0, stdout=salida, stderr="")

    def _curl(self, args, kw):
        self.curls.append(args)
        self.pruebas.append(self.reloj - 5000)
        if self.tarda == "cuelga":
            self.reloj += kw["timeout"]
            raise subprocess.TimeoutExpired(args, kw["timeout"])
        self.reloj += self.tarda
        r = self.respuestas.pop(0) if len(self.respuestas) > 1 else self.respuestas[0]
        codigo, espera, salida = (r, "", 0) if isinstance(r, str) else r
        return subprocess.CompletedProcess(
            args, salida, stdout=f"{codigo}\n{espera}",
            stderr=f"curl: Could not resolve host: {DIRECCION}" if salida else "",
        )

    def ordenes(self, que: str) -> list[tuple[str, ...]]:
        return [o for o in self.gh if o[:2] == ("issue", que)]


@pytest.fixture
def pasada(monkeypatch, capsys):
    def _pasada(respuestas, *args, direccion=DIRECCION, **kw):
        mundo = _Mundo(respuestas, **kw)
        monkeypatch.setattr(vp, "time", SimpleNamespace(
            monotonic=lambda: mundo.reloj, sleep=mundo.dormir
        ))
        monkeypatch.setattr(vp.subprocess, "run", mundo.run)
        monkeypatch.setenv("REPO", "x/y")
        monkeypatch.setenv("RUN_URL", "https://github.com/x/y/actions/runs/1")
        monkeypatch.setenv("PREDICTION_SERVICE_URL", direccion)
        monkeypatch.setattr(sys, "argv", ["vigilar_prediccion.py", *args])
        codigo = 0
        try:
            vp.main()
        except SystemExit as e:
            codigo = e.code
        mundo.codigo = codigo
        mundo.texto = "".join(capsys.readouterr())
        # El repo es publico: ni el registro ni los Issues dicen donde vive.
        assert "servicio-secreto" not in mundo.texto + repr(mundo.gh)
        return mundo

    return _pasada


def test_render_bien_ni_espera_ni_avisa(pasada):
    m = pasada(["200"])
    assert (m.codigo, m.esperas, len(m.curls)) == (0, [], 1)
    assert "::warning" not in m.texto
    assert {o[:2] for o in m.gh} == {("issue", "list")}


def test_render_vuelve_antes_de_la_hora_no_abre_issue(pasada):
    m = pasada(["429", "429", "200"])
    assert m.codigo == 0
    assert "::warning" in m.texto
    assert m.ordenes("create") == []
    assert m.esperas == [300, 300]


def test_render_caido_una_hora_abre_issue(pasada):
    m = pasada(["503"])
    assert m.codigo == 1
    (crear,) = m.ordenes("create")
    assert crear[crear.index("--title") + 1] == (
        "🔴 Monitor: la predicción (Render) lleva más de 1 h caída"
    )
    assert crear[crear.index("--label") + 1] == "monitor"
    assert m.pruebas[-1] == 3600


@pytest.mark.parametrize("tarda", [0, 1, 75])
def test_la_hora_es_de_reloj_no_de_intentos(pasada, tarda):
    m = pasada(["503"], tarda=tarda)
    assert m.pruebas[-1] == 3600
    assert max(m.esperas) == 300
    assert len(m.ordenes("create")) == 1


def test_sin_paciencia_prueba_una_vez(pasada):
    """Y no abre nada: con una sola prueba, «mas de 1 h» seria mentira."""
    m = pasada(["503"], "--sin-paciencia")
    assert (len(m.curls), m.esperas, m.codigo) == (1, [], 1)
    assert m.ordenes("create") == []


def test_con_su_issue_ya_abierto_no_espera_otra_hora(pasada):
    m = pasada(["503"], abiertos={TITULO: 7})
    assert (len(m.curls), m.esperas, m.codigo) == (1, [], 1)


def test_un_issue_ya_abierto_se_comenta_no_se_duplica(pasada):
    m = pasada(["503"], abiertos={WEB: 5, TITULO: 7})
    (comentario,) = m.ordenes("comment")
    assert comentario[2] == "7"
    assert m.ordenes("create") == m.ordenes("close") == []


def test_cierra_solo_su_issue(pasada):
    m = pasada(["200"], abiertos={WEB: 5, TITULO: 7, TITULO + " (a mano)": 8})
    assert [o[2] for o in m.ordenes("close")] == ["7"]
    assert m.codigo == 0
    m = pasada(["200"], abiertos={WEB: 5})
    assert m.ordenes("close") == m.ordenes("comment") == []


def test_un_429_y_un_503_quedan_en_el_mensaje(pasada):
    m = pasada(["429", "503", "200"])
    aviso = next(x for x in m.texto.splitlines() if x.startswith("::warning"))
    assert "429" in aviso and "503" in aviso
    m = pasada(["429", "503"])
    (crear,) = m.ordenes("create")
    cuerpo = crear[crear.index("--body") + 1]
    assert "429" in cuerpo and "503" in cuerpo
    assert "/actions/runs/1" in cuerpo


# ------------------------------------------------------------- curl por dentro


def test_se_identifica_y_no_usa_f(pasada):
    """Con `-f` se perderia si fue un 429 o un 503."""
    (orden,) = pasada(["200"]).curls
    assert "MMAStatusBot/1.0 (+https://mmastatus.app)" in orden
    assert orden[orden.index("--max-time") + 1] == "75"
    assert not any(a.startswith("-") and not a.startswith("--") and "f" in a for a in orden)
    assert "--fail" not in orden
    # Ni sigue redirecciones: una pagina de mantenimiento con 200 taparia la caida.
    assert "--location" not in orden
    assert not any(a.startswith("-") and not a.startswith("--") and "L" in a for a in orden)
    assert orden[-1] == f"{DIRECCION}/health"


def test_un_200_cortado_a_medias_no_vale(pasada):
    m = pasada([("200", "", 28)], "--sin-paciencia")
    assert m.codigo == 1
    assert "curl 28" in m.texto


def test_respeta_retry_after_sin_pasarse_de_la_hora(pasada):
    assert pasada([("429", "900", 0), "200"]).esperas == [900]
    assert pasada([("429", "20", 0), "200"]).esperas == [300]
    # Una espera enorme dejaria la hora en dos pruebas, y dos parpadeos no son una
    # caida: como mucho 15 min entre una y otra.
    m = pasada([("429", "86400", 0)])
    assert m.esperas[:3] == [900, 900, 900]
    assert len(m.pruebas) == 5
    assert m.pruebas[-1] == 3600
    raro = ("429", "Wed, 21 Oct 2026 07:28:00 GMT", 0)
    assert pasada([raro, "200"]).esperas == [300]


# --------------------------------------------- cuando falla otra cosa, no Render


@pytest.mark.parametrize("vacio", ["", "  \n"])
def test_sin_la_direccion_es_un_error_claro_no_render_caido(pasada, vacio):
    m = pasada(["503"], direccion=vacio)
    assert m.codigo == 1
    assert "::error" in m.texto and "PREDICTION_SERVICE_URL" in m.texto
    assert m.curls == m.gh == []


@pytest.mark.parametrize("respuesta", ["200", "503"])
def test_si_gh_falla_no_sale_en_verde(pasada, respuesta):
    m = pasada([respuesta], gh_falla=("issue list",))
    assert m.codigo == 1
    assert "::error" in m.texto and "gh" in m.texto
    assert m.ordenes("create") == []  # sin saber si ya hay uno, no se duplica


def test_si_no_puede_cerrar_su_issue_no_dice_que_lo_cerro(pasada):
    m = pasada(["200"], abiertos={TITULO: 7}, gh_falla=("issue close",))
    assert m.codigo == 1
    assert "Cerrado" not in m.texto
    assert len(m.ordenes("close")) == 3


def test_si_no_puede_abrir_el_issue_lo_dice(pasada):
    m = pasada(["503"], gh_falla=("issue create",))
    assert m.codigo == 1
    assert "::error" in m.texto
    assert len(m.ordenes("create")) == 3


# ------------------------------------------------------------- en el monitor


def test_en_el_peor_caso_cabe_en_el_job(pasada):
    """Render y gh colgados hasta el tope, siempre: sobran 5 min para el checkout."""
    m = pasada(["503"], tarda="cuelga", gh_cuelga=True)
    assert m.codigo == 1
    job = yaml.safe_load(FLUJO.read_text(encoding="utf-8"))["jobs"]["prediccion"]
    assert (m.reloj - 5000) / 60 + 5 <= job["timeout-minutes"] == 75


def test_el_monitor_lo_ejecuta_sin_instalar_nada():
    subprocess.run(
        [sys.executable, "-S", str(vp.RAIZ / "scripts" / "vigilar_prediccion.py"), "--help"],
        check=True, capture_output=True,
    )
