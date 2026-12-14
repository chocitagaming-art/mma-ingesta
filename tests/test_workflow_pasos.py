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

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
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


GH = """#!/bin/bash
n=$(( $(cat gh_veces 2>/dev/null || echo 0) + 1 )); echo $n > gh_veces
echo "$@" >> gh.log
case " $GH_FALLA " in *" $n "*) echo "HTTP 502" >&2; exit 1;; esac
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
        self.gh = self._lineas(carpeta / "gh.log")

    @staticmethod
    def _lineas(fichero: Path) -> list[str] | None:
        return fichero.read_text(encoding="utf-8").splitlines() if fichero.exists() else None


@pytest.fixture
def correr(tmp_path):
    def _correr(workflow: str, nombre: str, contexto: dict | None = None, gh_falla=""):
        contexto = {"github.repository": "x/y", **(contexto or {})}
        (job,) = yaml.safe_load(
            (WORKFLOWS / workflow).read_text(encoding="utf-8")
        )["jobs"].values()
        (paso,) = [p for p in job["steps"] if p.get("name") == nombre]

        bin_ = tmp_path / "bin"
        bin_.mkdir()
        for comando, guion in {
            "gh": GH, "python": PYTHON, "python3": PYTHON, "jq": JQ,
            "sleep": "#!/bin/bash\n",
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
    return [re.search(r"duration_minutes=(\d+)", linea).group(1) for linea in gh]


@pytest.mark.parametrize("nombre", LANZAR)
def test_el_centinela_lanza_a_y_b_una_vez(correr, nombre):
    r = correr("live-sentinel.yml", nombre, A_Y_B)
    assert r.codigo == 0, r.texto
    assert all(linea.startswith(f"workflow run {LANZAR[nombre]} -R x/y ") for linea in r.gh)
    assert _minutos(r.gh) == ["245", "235"]


@pytest.mark.parametrize("nombre", LANZAR)
def test_si_falla_el_dispatch_de_b_se_reintenta(correr, nombre):
    r = correr("live-sentinel.yml", nombre, A_Y_B, gh_falla="2 3")
    assert r.codigo == 0, r.texto
    assert _minutos(r.gh) == ["245", "235", "235", "235"]  # A, una sola vez


@pytest.mark.parametrize("nombre", LANZAR)
def test_si_b_no_entra_nunca_se_rinde_en_rojo(correr, nombre):
    r = correr("live-sentinel.yml", nombre, A_Y_B, gh_falla="2 3 4 5 6 7 8 9")
    assert r.codigo != 0
    assert _minutos(r.gh) == ["245", "235", "235", "235", "235"]
    assert "::error" in r.texto


@pytest.mark.parametrize("nombre", LANZAR)
def test_si_falla_a_no_se_lanza_b_suelta(correr, nombre):
    """Como siempre: el centinela de la hora siguiente vera cero vivos y lanzara
    los dos."""
    r = correr("live-sentinel.yml", nombre, A_Y_B, gh_falla="1")
    assert r.codigo != 0
    assert _minutos(r.gh) == ["245"]
