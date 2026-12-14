"""Los pasos de bash de los workflows del directo, EJECUTADOS.

`test_workflow_guards.py` lee el YAML; aqui se corre el `run:` de verdad, con
`bash -e` como GitHub y con `gh`, `python`, `jq` y `sleep` de mentira. Ni red ni
base de datos.

Las expresiones `${{ }}` se sustituyen como lo hace GitHub: en el TEXTO del guion
antes de ejecutarlo. Por eso una entrada interpolada en un `run:` se ejecuta aqui
igual que se ejecutaria alli.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.live_sentinel import SUENO_MAXIMO_MINUTOS

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
HOSTIL = "20261212; touch pwned"
EXPRESION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)


def _bash() -> str | None:
    """En Windows, el de Git: el de System32 es WSL y no ve estas rutas."""
    ruta = shutil.which("bash")
    if os.name != "nt":
        return ruta
    if ruta and "system32" not in ruta.lower() and "windowsapps" not in ruta.lower():
        return ruta
    for padre in Path(shutil.which("git") or "").parents:
        if (padre / "usr" / "bin" / "bash.exe").is_file():
            return str(padre / "usr" / "bin" / "bash.exe")
    return None


BASH = _bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="sin bash")


# ---------------------------------------------- un `${{ }}` de andar por casa


def _termino(texto: str, contexto: dict):
    for operador in ("==", "!="):
        if operador in texto:
            a, b = (_termino(t, contexto) or "" for t in texto.split(operador))
            return (a == b) is (operador == "==")
    texto = texto.strip()
    if texto.startswith("'"):
        return texto[1:-1]
    if texto in ("true", "false"):
        return texto == "true"
    return contexto.get(texto, "")


def _expandir(texto: str, contexto: dict) -> str:
    def valor(m: re.Match) -> str:
        resultado = ""
        for opcion in m.group(1).split("||"):
            for parte in opcion.split("&&"):
                resultado = _termino(parte, contexto)
                if not resultado:
                    break
            if resultado:
                break
        if isinstance(resultado, bool):
            return str(resultado).lower()
        return resultado or ""

    return EXPRESION.sub(valor, texto)


# ------------------------------------------------------- correr un paso


# GH_FALLA: que dispatches fallan (1 = el primero). GH_SIN_VER: cuantas veces dice
# `gh run list` que no hay ningun run antes de ver uno; "error" = falla siempre.
GH = """#!/bin/bash
echo "$@" >> gh.log
n=$(grep -c "^$1 $2 " gh.log)
if [ "$1 $2" = "run list" ]; then
  if [ "$GH_SIN_VER" = "error" ]; then echo "HTTP 502" >&2; exit 1; fi
  if [ "$n" -gt "$GH_SIN_VER" ]; then echo 1; else echo 0; fi
  exit 0
fi
case " $GH_FALLA " in *" $n "*) echo "HTTP 502" >&2; exit 1;; esac
"""
SLEEP = """#!/bin/bash
echo "$1" >> sleep.log
echo "sleep $1" >> gh.log
"""
PYTHON = """#!/bin/bash
if [ "$1" = "-c" ]; then exec "$PYTHON_DE_VERDAD" "$@"; fi
printf '%s\\n' "$@" > argumentos
echo '{"hay_evento": false, "estado": "SIN_VELADA", "veladas": []}'
"""
JQ = """#!/bin/bash
cat > /dev/null
if [ "$2" = ".estado" ]; then echo SIN_VELADA; fi
"""


class Resultado:
    def __init__(self, carpeta: Path, proceso: subprocess.CompletedProcess):
        self.codigo = proceso.returncode
        self.texto = proceso.stdout + proceso.stderr
        self.pwned = (carpeta / "pwned").exists()
        self.argumentos = self._lineas(carpeta / "argumentos")
        # Los dispatches, los recuentos y las esperas, en orden.
        self.gh = self._lineas(carpeta / "gh.log")
        self.esperas = [int(s) for s in self._lineas(carpeta / "sleep.log") or []]

    @staticmethod
    def _lineas(fichero: Path) -> list[str] | None:
        return fichero.read_text(encoding="utf-8").splitlines() if fichero.exists() else None


@pytest.fixture
def correr(tmp_path):
    def _correr(workflow: str, nombre: str, contexto: dict | None = None, gh_falla="", gh_sin_ver=0):
        contexto = {"github.repository": "x/y", **(contexto or {})}
        (job,) = yaml.safe_load(
            (WORKFLOWS / workflow).read_text(encoding="utf-8")
        )["jobs"].values()
        (paso,) = [p for p in job["steps"] if p.get("name") == nombre]

        bin_ = tmp_path / "bin"
        bin_.mkdir()
        for comando, guion in {
            "gh": GH, "python": PYTHON, "python3": PYTHON, "jq": JQ,
            "sleep": SLEEP,
        }.items():
            (bin_ / comando).write_text(guion, encoding="utf-8", newline="\n")
            (bin_ / comando).chmod(0o755)
        (tmp_path / "paso.sh").write_text(
            _expandir(paso["run"], contexto), encoding="utf-8", newline="\n"
        )
        entorno = {
            **os.environ,
            "PATH": os.pathsep.join([str(bin_), str(Path(BASH).parent), os.environ["PATH"]]),
            "PYTHON_DE_VERDAD": Path(sys.executable).as_posix(),
            "GH_FALLA": gh_falla,
            "GH_SIN_VER": str(gh_sin_ver),
            "GITHUB_OUTPUT": "salida.txt",
            "GITHUB_STEP_SUMMARY": "resumen.txt",
            **{k: _expandir(str(v), contexto) for k, v in (paso.get("env") or {}).items()},
        }
        proceso = subprocess.run(
            [BASH, "-e", "paso.sh"], cwd=tmp_path, env=entorno,
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        return Resultado(tmp_path, proceso)

    return _correr


# --------------------------------------------- el bucle y la captura


BUCLE = ("live-event-loop.yml", "Run bounded live loop")
CAPTURA = ("capture-live-samples.yml", "Capture samples")


@pytest.mark.parametrize("contexto", [
    {},  # sin inputs, como los manda un cron
    {"inputs.duration_minutes": "235", "inputs.interval_seconds": "20",
     "inputs.dates": "", "inputs.dry_run": False},
], ids=["vacio", "por_defecto"])
def test_el_bucle_por_defecto_hace_lo_de_siempre(correr, contexto):
    r = correr(*BUCLE, contexto)
    assert r.codigo == 0, r.texto
    assert r.argumentos == [
        "-m", "src.scrapers.espn_live_results",
        "--duration-minutes", "235", "--interval-seconds", "20",
    ]


def test_el_ensayo_del_bucle(correr):
    r = correr(*BUCLE, {
        "inputs.duration_minutes": "2", "inputs.interval_seconds": "20",
        "inputs.dates": "20261212", "inputs.dry_run": True,
    })
    assert r.codigo == 0, r.texto
    assert r.argumentos[2:] == [
        "--duration-minutes", "2", "--interval-seconds", "20",
        "--dates", "20261212", "--dry-run",
    ]


def test_la_captura_sin_inputs_usa_los_del_script(correr):
    r = correr(*CAPTURA)
    assert r.codigo == 0, r.texto
    assert r.argumentos == ["-m", "scripts.capture_live_samples", "--out", "samples"]


def test_la_captura_que_lanza_el_centinela(correr):
    r = correr(*CAPTURA, {
        "inputs.duration_minutes": "245", "inputs.interval_seconds": "120", "inputs.dates": "",
    })
    assert r.codigo == 0, r.texto
    assert r.argumentos[2:] == [
        "--out", "samples", "--duration-minutes", "245", "--interval-seconds", "120",
    ]


@pytest.mark.parametrize("paso", [BUCLE, CAPTURA], ids=["bucle", "captura"])
def test_una_ventana_de_fechas_vale(correr, paso):
    r = correr(*paso, {"inputs.dates": "20261212-20261213"})
    assert r.codigo == 0, r.texto
    assert "20261212-20261213" in r.argumentos


@pytest.mark.parametrize("valor", [HOSTIL, "$(touch pwned)", '"; touch pwned; "', "--once"])
@pytest.mark.parametrize("entrada", ["duration_minutes", "interval_seconds", "dates"])
@pytest.mark.parametrize("paso", [BUCLE, CAPTURA], ids=["bucle", "captura"])
def test_una_entrada_hostil_se_rechaza(correr, paso, entrada, valor):
    r = correr(*paso, {f"inputs.{entrada}": valor})
    assert not r.pwned, "la entrada se ha ejecutado en la shell"
    assert r.codigo != 0
    assert r.argumentos is None, "el programa ha llegado a arrancar"


# ------------------------------------------------------- el centinela


PLAN = ("live-sentinel.yml", "Hay velada?")


@pytest.mark.parametrize("horas, esperado", [("", "5"), ("5", "5"), ("800", "800")])
def test_el_plan_del_centinela(correr, horas, esperado):
    r = correr(*PLAN, {"inputs.lookahead_hours": horas})
    assert r.codigo == 0, r.texto
    assert r.argumentos == [
        "-m", "scripts.live_sentinel", "--lookahead-hours", esperado, "--json",
    ]


@pytest.mark.parametrize("valor", ["5; touch pwned", "$(touch pwned)", '5"; touch pwned; "'])
def test_un_lookahead_hostil_se_rechaza(correr, valor):
    r = correr(*PLAN, {"inputs.lookahead_hours": valor})
    assert not r.pwned
    assert r.codigo != 0
    assert r.argumentos is None


def test_el_ensayo_del_centinela_no_ejecuta_el_nombre_de_la_velada(correr):
    """El plan lleva el nombre de la velada, que viene de ufc.com."""
    r = correr("live-sentinel.yml", "Ensayo — el plan y los dos recuentos, sin disparar", {
        "inputs.dry_run": True,
        "steps.plan.outputs.hay_evento": "true",
        "steps.plan.outputs.plan": '{"nombre": "UFC $(touch pwned) O\'Malley"}',
        "steps.guard.outputs.vivos": "0",
        "steps.guard_cap.outputs.vivas": "2",
    })
    assert r.codigo == 0, r.texto
    assert not r.pwned
    assert "$(touch pwned) O'Malley" in r.texto
    assert re.search(r"lanzaria el bucle:\s+true", r.texto)
    assert re.search(r"lanzaria la captura:\s+false", r.texto)


# El relevo B. Si su dispatch falla, A se queda sola y el recuento de los
# centinelas siguientes la ve viva y no repone nada: cuando A muere, hay un hueco.

LANZAR = {
    "Lanzar el bucle": "live-event-loop.yml",
    "Lanzar la captura cruda (plan B)": "capture-live-samples.yml",
}
A_Y_B = {
    "steps.plan.outputs.minutos_a": "245", "steps.plan.outputs.minutos_b": "235",
    "steps.plan.outputs.nombre": "UFC 1104", "steps.plan.outputs.event_id": "1104",
}


def _minutos(gh: list[str]) -> list[str]:
    """Los minutos de cada dispatch: 245 es A, 235 es B."""
    return [
        re.search(r"duration_minutes=(\d+)", linea).group(1)
        for linea in gh if linea.startswith("workflow run ")
    ]


def _antes_de_b(gh: list[str]) -> list[str]:
    (primera_b, *_) = [i for i, linea in enumerate(gh) if "duration_minutes=235" in linea]
    return gh[:primera_b]


@pytest.mark.parametrize("nombre", LANZAR)
def test_el_centinela_lanza_a_y_b_una_vez(correr, nombre):
    r = correr("live-sentinel.yml", nombre, A_Y_B)
    assert r.codigo == 0, r.texto
    assert all(LANZAR[nombre] in linea and "-R x/y " in linea for linea in r.gh)
    assert _minutos(r.gh) == ["245", "235"]
    assert r.esperas == []  # si A se ve a la primera, ni un segundo de mas


@pytest.mark.parametrize("nombre", LANZAR)
def test_b_no_se_lanza_hasta_que_a_tiene_el_grupo(correr, nombre):
    """GitHub no garantiza el orden: si B entra primero, corre sus 235 min y el
    relevo cae en pleno estelar."""
    r = correr("live-sentinel.yml", nombre, A_Y_B, gh_sin_ver=3)
    assert r.codigo == 0, r.texto
    antes = _antes_de_b(r.gh)
    assert _minutos(antes) == ["245"]
    recuentos = [linea for linea in antes if linea.startswith("run list ")]
    assert len(recuentos) == 4
    assert all(f"-w {LANZAR[nombre]} " in linea for linea in recuentos)
    # `pending` es un run que espera detras de otro: ese no tiene el grupo.
    assert '"queued"' in recuentos[0] and '"in_progress"' in recuentos[0]


@pytest.mark.parametrize("sin_ver", [999, "error"])
@pytest.mark.parametrize("nombre", LANZAR)
def test_si_a_no_aparece_se_avisa_y_b_sale_igual(correr, nombre, sin_ver):
    r = correr("live-sentinel.yml", nombre, A_Y_B, gh_sin_ver=sin_ver)
    assert r.codigo == 0, r.texto
    assert _minutos(r.gh) == ["245", "235"]
    assert "::warning" in r.texto
    assert 60 <= sum(r.esperas) <= 90


@pytest.mark.parametrize("nombre", LANZAR)
def test_si_falla_el_dispatch_de_b_se_reintenta(correr, nombre):
    r = correr("live-sentinel.yml", nombre, A_Y_B, gh_falla="2 3")
    assert r.codigo == 0, r.texto
    assert _minutos(r.gh) == ["245", "235", "235", "235"]  # A, una sola vez


@pytest.mark.parametrize("nombre", LANZAR)
def test_si_b_no_entra_nunca_se_rinde_en_rojo(correr, nombre):
    """Insiste unos 5 min, y hasta en el peor caso cabe en el job detras del
    sueno mas largo."""
    r = correr(
        "live-sentinel.yml", nombre, A_Y_B,
        gh_falla=" ".join(str(n) for n in range(2, 100)), gh_sin_ver=999,
    )
    assert r.codigo != 0
    minutos = _minutos(r.gh)
    assert minutos[0] == "245" and set(minutos[1:]) == {"235"}
    assert "::error" in r.texto

    tras_la_primera_b = r.gh[len(_antes_de_b(r.gh)):]
    insistiendo = sum(int(x.split()[1]) for x in tras_la_primera_b if x.startswith("sleep "))
    assert 270 <= insistiendo <= 330

    job = yaml.safe_load((WORKFLOWS / "live-sentinel.yml").read_text(encoding="utf-8"))
    libres = job["jobs"]["centinela"]["timeout-minutes"] - SUENO_MAXIMO_MINUTOS
    assert 2 * sum(r.esperas) / 60 + 10 < libres  # bucle y captura, y 10 min de margen


@pytest.mark.parametrize("nombre", LANZAR)
def test_si_falla_a_no_se_lanza_b_suelta(correr, nombre):
    """Como siempre: el centinela de la hora siguiente vera cero vivos y lanzara
    los dos."""
    r = correr("live-sentinel.yml", nombre, A_Y_B, gh_falla="1")
    assert r.codigo != 0
    assert _minutos(r.gh) == ["245"]


# ------------------------------------------------- el vigilante y el monitor


VIGILAR = ("live-watchdog.yml", "Esta vivo el bucle y entrando dato?")


def test_el_vigilante_sin_inputs(correr):
    r = correr(*VIGILAR)
    assert r.codigo == 0, r.texto
    assert r.argumentos == ["-m", "scripts.live_watchdog", "--json"]


def test_el_estado_fingido_del_ensayo(correr, tmp_path):
    r = correr(*VIGILAR, {"inputs.simular_estado": "CAIDO", "inputs.dry_run": True})
    assert r.codigo == 0, r.texto
    assert "estado=CAIDO\nsimulado=true" in (tmp_path / "salida.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("valor", ["caido", "OK; touch pwned", "OK\nsimulado=false"])
def test_un_estado_fingido_raro_se_rechaza(correr, valor):
    r = correr(*VIGILAR, {"inputs.simular_estado": valor, "inputs.dry_run": True})
    assert not r.pwned
    assert r.codigo != 0


def test_fuera_de_un_ensayo_el_estado_fingido_ni_se_mira(correr, tmp_path):
    """Un despiste en el formulario no puede tumbar una pasada de verdad."""
    r = correr(*VIGILAR, {"inputs.simular_estado": "caido", "inputs.dry_run": False})
    assert r.codigo == 0, r.texto
    assert "estado=SIN_VELADA" in (tmp_path / "salida.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("ensayo, extra", [("", []), (False, []), (True, ["--fingir-parado"])])
def test_el_monitor_vigila_el_despertador(correr, ensayo, extra):
    r = correr("monitor.yml", "Vigilar el despertador", {"inputs.test_despertador": ensayo})
    assert r.codigo == 0, r.texto
    assert r.argumentos == ["scripts/vigilar_despertador.py", *extra]
