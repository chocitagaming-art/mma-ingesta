"""¿Lleva una hora caido el servicio de prediccion (Render)? Lo pregunta monitor.yml.

POR QUE ESPERA. Hasta diciembre de 2026 dos respuestas malas en 5 s ya mandaban un
correo, y casi siempre eran un 429 o un 503 suelto. Ahora se insiste hasta una hora
y solo se avisa si no ha contestado bien NI UNA vez (s36).

LA HORA ES DE RELOJ, dentro de una misma pasada. Contar pasadas no vale: GitHub
sirve el cron del monitor cada 1-4 h, no cada 15 min. Por eso va en un job aparte,
con su propio grupo: mientras espera, la web se sigue mirando.

Un Issue propio, con la etiqueta `monitor` (la que cuenta /estado) y buscado por
titulo EXACTO, porque el de la web lleva la misma. Si ya esta abierto se prueba una
sola vez: el correo ya salio, y esperar otra hora en cada pasada no aporta nada.

SI FALLA OTRA COSA, NO ES RENDER: sin la direccion, o si `gh` no contesta, sale en
rojo diciendo eso. Nunca «caido» ni «bien».

El repo es publico y la direccion es un secreto: no se imprime, ni los errores de
curl, que nombran el servidor.

Solo biblioteca estandar, `curl` y `gh`: el monitor no instala dependencias.

    GH_TOKEN=... REPO=dueno/repo PREDICTION_SERVICE_URL=... \\
        python scripts/vigilar_prediccion.py [--sin-paciencia]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
ETIQUETA = "monitor"
TITULO = "🔴 Monitor: la predicción (Render) lleva más de 1 h caída"
IDENTIDAD = "MMAStatusBot/1.0 (+https://mmastatus.app)"

# En segundos. En el peor caso todo junto son unos 68 min, y el job tiene 75: si se
# sube algo, test_en_el_peor_caso_cabe_en_el_job lo dice.
PACIENCIA = 60 * 60
ENTRE_INTENTOS = 5 * 60
TOPE_RETRY_AFTER = 15 * 60  # con mas, la hora se quedaria en dos pruebas sueltas
TOPE_CURL = 75  # Render tarda ~50 s en despertar
TOPE_GH = 30
INTENTOS_GH = 3

OK, SE_RECUPERO, CAIDO, SIGUE = "ok", "se_recupero", "caido", "sigue"


@dataclass(frozen=True)
class Intento:
    codigo: str  # el HTTP, o por que no lo hubo
    retry_after: int = 0

    @property
    def bien(self) -> bool:
        return self.codigo == "200"


@dataclass(frozen=True)
class Veredicto:
    estado: str
    minutos: int
    codigos: list[str]


def decidir(
    intentos: list[Intento], ahora: float, inicio: float, paciencia: float
) -> Veredicto:
    """Que se sabe tras el ultimo intento. SIGUE = todavia no toca avisar."""
    if intentos[-1].bien:
        estado = OK if len(intentos) == 1 else SE_RECUPERO
    else:
        estado = CAIDO if ahora - inicio >= paciencia else SIGUE
    return Veredicto(estado, int((ahora - inicio) // 60), [i.codigo for i in intentos])


def probar(direccion: str) -> Intento:
    """Un GET a /health. Sin `-f`, que no deja distinguir un 429 de un 503."""
    try:
        r = subprocess.run(
            ["curl", "-s", "--max-time", str(TOPE_CURL), "-A", IDENTIDAD, "-o", os.devnull,
             "-w", "%{http_code}\n%header{retry-after}", f"{direccion}/health"],
            capture_output=True, text=True, encoding="utf-8", timeout=TOPE_CURL + 5,
        )
    except subprocess.TimeoutExpired:
        return Intento("sin respuesta")
    if r.returncode:
        return Intento(f"sin respuesta (curl {r.returncode})")
    codigo, _, espera = r.stdout.partition("\n")
    espera = espera.strip()
    # Tambien puede venir como fecha: entonces, la espera de siempre.
    return Intento(codigo, int(espera) if espera.isascii() and espera.isdigit() else 0)


def sondear(direccion: str, paciencia: float) -> Veredicto:
    inicio = time.monotonic()
    intentos: list[Intento] = []
    while True:
        intentos.append(probar(direccion))
        ahora = time.monotonic()
        veredicto = decidir(intentos, ahora, inicio, paciencia)
        ultimo = intentos[-1]
        pide = f", pide esperar {ultimo.retry_after} s" if ultimo.retry_after else ""
        print(f"Intento {len(intentos)}, minuto {veredicto.minutos}: {ultimo.codigo}{pide}")
        if veredicto.estado != SIGUE:
            return veredicto
        # El ultimo intento cae justo al cumplirse la hora.
        espera = max(ENTRE_INTENTOS, min(ultimo.retry_after, TOPE_RETRY_AFTER))
        time.sleep(min(espera, inicio + paciencia - ahora))


class GhNoContesta(Exception):
    pass


def _gh(*args: str) -> str:
    return subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True, encoding="utf-8",
        timeout=TOPE_GH,
    ).stdout


def _insistir(accion: Callable[[], object]):
    for intento in range(INTENTOS_GH):
        if intento:
            time.sleep(10)
        try:
            return accion()
        except subprocess.CalledProcessError as e:
            print(f"gh, intento {intento + 1}: {(e.stderr or '').strip()}", file=sys.stderr)
        except subprocess.TimeoutExpired:
            print(f"gh, intento {intento + 1}: no contesta", file=sys.stderr)
        except (ValueError, KeyError, TypeError) as e:
            print(f"gh, intento {intento + 1}: respuesta rara ({e!r})", file=sys.stderr)
    raise GhNoContesta


def su_issue(repo: str) -> int | None:
    abiertos = json.loads(_gh(
        "issue", "list", "--repo", repo, "--label", ETIQUETA,
        "--state", "open", "--limit", "100", "--json", "number,title",
    ))
    return next((i["number"] for i in abiertos if i["title"] == TITULO), None)


def avisar(repo: str, veredicto: Veredicto, puede_abrir: bool, run_url: str) -> None:
    """Deja el Issue como toca. Vuelve a buscarlo: entre medias ha pasado una hora."""
    numero = su_issue(repo)
    ahora = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC"
    run = f"[Ver el run]({run_url})"
    if veredicto.estado != CAIDO:
        if numero is not None:
            _gh("issue", "close", str(numero), "--repo", repo, "--comment",
                f"✅ **{ahora}**: el servicio vuelve a contestar bien. Cierro el aviso. {run}")
            print(f"Cerrado: #{numero}")
    elif numero is not None:
        _gh("issue", "comment", str(numero), "--repo", repo, "--body",
            f"⛔ **{ahora}**: sigue sin contestar bien ({veredicto.codigos[-1]}). {run}")
        print(f"Comentado: #{numero}")
    elif puede_abrir:
        _gh("label", "create", ETIQUETA, "--repo", repo, "--color", "D73A4A",
            "--description", "Alertas del monitor de la web", "--force")
        cuerpo = (
            f"⛔ **{ahora}**: el servicio de predicción no ha contestado bien ni una vez en "
            f"{veredicto.minutos} minutos.\n\n"
            f"**Respuestas, en orden:** {', '.join(veredicto.codigos)}\n\n"
            "**Qué significa:** la web funciona, pero «Predecir» puede no dar resultado.\n\n"
            "**Qué mirar:** el servicio en el panel de Render (Logs y Events). Un 429 es que "
            "rechaza las peticiones; un 503 o «sin respuesta», que no arranca. Si todo son "
            "429, puede que solo rechace a GitHub: prueba «Predecir» en la web.\n\n"
            f"Se cierra solo cuando vuelva a contestar. {run}"
        )
        print("Abierto:", _gh("issue", "create", "--repo", repo, "--title", TITULO,
                              "--label", ETIQUETA, "--body", cuerpo).strip())


def main() -> None:
    ap = argparse.ArgumentParser(description="Vigila el servicio de prediccion de Render.")
    ap.add_argument(
        "--sin-paciencia", action="store_true",
        help="un solo intento, sin esperar la hora: comenta o cierra su Issue, pero no lo abre",
    )
    args = ap.parse_args()

    direccion = os.environ.get("PREDICTION_SERVICE_URL", "").strip().rstrip("/")
    if not direccion:
        print("::error title=Predicción::El secreto PREDICTION_SERVICE_URL está vacío: no se "
              "ha comprobado nada. No significa que Render esté caído.")
        raise SystemExit(1)
    repo = os.environ["REPO"]

    paciencia = 0 if args.sin_paciencia else PACIENCIA
    try:
        if paciencia and _insistir(lambda: su_issue(repo)) is not None:
            print("Su Issue ya está abierto: una sola prueba.")
            paciencia = 0
    except GhNoContesta:
        print("No se sabe si su Issue está abierto: se espera la hora entera.")

    veredicto = sondear(direccion, paciencia)
    codigos = ", ".join(veredicto.codigos)
    if veredicto.estado == CAIDO:
        resumen = f"Render no contesta bien tras {veredicto.minutos} min ({codigos})."
        print(f"::error title=Predicción::{resumen}")
    elif veredicto.estado == SE_RECUPERO:
        resumen = f"Render ha tardado {veredicto.minutos} min en contestar bien ({codigos})."
        print(f"::warning title=Predicción::{resumen}")
    else:
        resumen = "Render contesta bien."
        print(resumen)

    try:
        _insistir(lambda: avisar(repo, veredicto, paciencia > 0, os.environ.get("RUN_URL", "")))
    except GhNoContesta:
        print(f"::error title=Predicción::{resumen} Pero gh ha fallado {INTENTOS_GH} veces y "
              "el Issue puede no estar al día.")
        raise SystemExit(1) from None
    if veredicto.estado == CAIDO:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
