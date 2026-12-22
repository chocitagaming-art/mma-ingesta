"""render-diagnostico.yml writes to a PUBLIC log: nothing personal may get out.

22-dic-2026: Render's deploy events carry the email of whoever launched the
deploy, and it reached the public log. The filter is run here for real, with the
`redactar` function taken from the YAML itself.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

RUTA = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "render-diagnostico.yml"
BASH = shutil.which("bash")


def _guiones():
    pasos = yaml.safe_load(RUTA.read_text(encoding="utf-8"))["jobs"]["diagnostico"]["steps"]
    return {p["name"]: p["run"] for p in pasos if "run" in p}


def _filtros():
    encontrados = {}
    for nombre, guion in _guiones().items():
        funcion = re.search(r"^redactar\(\) \{\n.*?^\}", guion, re.S | re.M)
        if funcion:
            encontrados[nombre] = funcion.group(0)
    return encontrados


def test_hay_dos_filtros_y_son_iguales():
    filtros = _filtros()
    assert len(filtros) == 2
    assert len(set(filtros.values())) == 1


@pytest.mark.skipif(BASH is None, reason="needs bash")
@pytest.mark.parametrize(
    ("entra", "prohibido", "queda"),
    [
        ('{"user":{"email":"alguien.x+1@example.com","id":"usr-1"}}', "example.com", '"id":"usr-1"'),
        ("postgresql://usuario:clave@host.neon.tech/db", "clave", "host.neon.tech/db"),
        ("rnd_abcdefghijk123", "abcdefghijk123", "rnd_***"),
        # Render prints it in the boot log, and the address is a secret.
        ("live at https://mi-servicio.onrender.com now", "mi-servicio", "live at"),
    ],
)
def test_el_filtro_tacha_correos_y_claves(entra, prohibido, queda):
    for filtro in _filtros().values():
        r = subprocess.run(
            [BASH, "-c", f"{filtro}\nredactar"], input=entra.encode(), capture_output=True, check=True
        )
        salida = r.stdout.decode()
        assert prohibido not in salida
        assert queda in salida


def test_los_eventos_y_los_logs_pasan_por_el_filtro():
    guiones = _guiones()
    estado = guiones["Estado del servicio"]
    assert estado.count("api.render.com") == estado.count("| redactar")
    assert guiones["Lineas de log (tachadas)"].rstrip().endswith("| redactar")


def test_el_recuento_no_imprime_nombres():
    guion = _guiones()["Servicios que gastan el cupo gratis"]
    assert ".name" not in guion
    assert "serviceDetails.url" not in guion
