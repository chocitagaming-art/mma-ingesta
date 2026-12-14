"""¿Sigue en marcha el despertador de Cloudflare? Lo pregunta monitor.yml.

POR QUE. Desde sola-2 (dic-2026) el Worker de `despertador/` lanza el centinela
cada hora. Si se para (llave caducada, Worker borrado), nada falla: se vuelve sin
avisar al reloj de GitHub, que sirve los crons de 1 a 3 veces al dia. Un reloj
muerto no avisa de si mismo, asi que se mira desde fuera.

QUE MIRA: el ultimo run de live-sentinel.yml con event=workflow_dispatch. Si tiene
mas de 3 h, esta parado. Da igual como acabara: mientras un centinela duerme los
demas salen en `cancelled`, y eso tambien prueba que el despertador los lanzo.

LO QUE NO DISTINGUE: un centinela lanzado a mano es tambien un workflow_dispatch
de la misma cuenta. Cuenta como latido y puede tapar una parada hasta 3 h.

CUANDO EMPIEZA: solo, al ver tres lanzamientos seguidos a una hora uno de otro.
Antes del despliegue solo hay lanzamientos a mano sueltos y no dice nada.

SI LA API NO CONTESTA dice «no se ha podido comprobar», nunca «parado»: ni abre ni
cierra avisos, solo deja el run en rojo.

Un Issue por problema (etiqueta `despertador`), aparte del de la web: GitHub manda
el correo al ABRIR un Issue, no al comentar, y el de la llave dura semanas.

Solo biblioteca estandar y `gh`: el monitor no instala dependencias.

    GH_TOKEN=... REPO=dueno/repo python scripts/vigilar_despertador.py [--fingir-parado]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
CENTINELA = "live-sentinel.yml"
ETIQUETA = "despertador"

# El dia que caduca la llave GITHUB_DISPATCH_TOKEN. AL RENOVARLA, CAMBIAR ESTO.
CADUCA_LLAVE = date(2027, 3, 9)
DIAS_DE_AVISO = 14

SILENCIO_MAXIMO = timedelta(hours=3)
# Lo que separa dos lanzamientos del despertador: una hora, con margen.
UNA_HORA = (timedelta(minutes=50), timedelta(minutes=70))

PARADO = "🔴 Despertador parado: el centinela no arranca a su hora"
RENOVAR = "🟠 Despertador: hay que renovar la llave de GitHub"
NO_COMPROBADO = "No se ha podido comprobar el despertador"


def estrenado(lanzamientos: list[datetime]) -> bool:
    """¿Ha llegado a funcionar? Tres seguidos a una hora no los lanza una persona."""
    orden = sorted(lanzamientos, reverse=True)
    horario = [UNA_HORA[0] <= a - b <= UNA_HORA[1] for a, b in zip(orden, orden[1:])]
    return any(a and b for a, b in zip(horario, horario[1:]))


def revisar(lanzamientos: list[datetime] | None, ahora: datetime) -> dict[str, str]:
    """{titulo: cuerpo} de lo que va mal. `None` = la API no ha contestado."""
    avisos: dict[str, str] = {}
    if lanzamientos is None:
        avisos[NO_COMPROBADO] = "La API de GitHub no ha contestado. No significa que este parado."
    elif estrenado(lanzamientos) and ahora - max(lanzamientos) > SILENCIO_MAXIMO:
        avisos[PARADO] = (
            f"El último centinela lanzado desde fuera es de las "
            f"{max(lanzamientos):%Y-%m-%d %H:%M} UTC, y debería haber uno cada hora.\n\n"
            "**Qué mirar:** el Worker `mma-despertador` en el panel de Cloudflare (Logs). Un 401 "
            "es la llave de GitHub: caducada o borrada.\n\n"
            "**Mientras tanto,** si hoy hay velada, lanza el centinela a mano: "
            f"`gh workflow run {CENTINELA}`."
        )
    quedan = (CADUCA_LLAVE - ahora.date()).days
    if quedan <= DIAS_DE_AVISO:
        cuando = f"caduca en {quedan} días" if quedan > 0 else "ya ha caducado o caduca hoy"
        avisos[RENOVAR] = (
            f"La llave `GITHUB_DISPATCH_TOKEN` {cuando} ({CADUCA_LLAVE:%d-%m-%Y}). Sin ella el "
            "despertador no lanza nada.\n\n"
            "Pasos en la cabecera de `despertador/wrangler.toml`. Después, pon la fecha nueva en "
            "`CADUCA_LLAVE`, en `scripts/vigilar_despertador.py`, y este aviso se cierra solo."
        )
    return avisos


def cambios(avisos: dict[str, str], abiertos: dict[str, int]) -> tuple[list[str], list[int]]:
    """(titulos que abrir, numeros que cerrar), dados los Issues ya abiertos."""
    abrir = [t for t in avisos if t != NO_COMPROBADO and t not in abiertos]
    siguen = set(avisos) | ({PARADO} if NO_COMPROBADO in avisos else set())
    return abrir, [n for t, n in abiertos.items() if t not in siguen]


def _gh(*args: str) -> str:
    return subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout


def leer_lanzamientos(repo: str) -> list[datetime] | None:
    ruta = f"repos/{repo}/actions/workflows/{CENTINELA}/runs?event=workflow_dispatch&per_page=100"
    for intento in range(3):
        if intento:
            time.sleep(10)
        try:
            runs = json.loads(_gh("api", ruta))["workflow_runs"]
            return [datetime.fromisoformat(r["created_at"]) for r in runs]
        except subprocess.CalledProcessError as e:
            print(f"intento {intento + 1}: {e.stderr.strip()}", file=sys.stderr)
        except (ValueError, KeyError, TypeError) as e:
            print(f"intento {intento + 1}: respuesta rara ({e!r})", file=sys.stderr)
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description="Vigila el despertador de Cloudflare.")
    ap.add_argument(
        "--fingir-parado", action="store_true",
        help="ENSAYO: abre el aviso de parado como si llevase 4 h sin lanzar",
    )
    args = ap.parse_args()

    repo = os.environ["REPO"]
    ahora = datetime.now(timezone.utc)
    if args.fingir_parado:
        lanzamientos = [ahora - timedelta(hours=4 + i) for i in range(3)]
    else:
        lanzamientos = leer_lanzamientos(repo)
    avisos = revisar(lanzamientos, ahora)
    if args.fingir_parado:
        avisos[PARADO] = "**ENSAYO: no pasa nada.** Se cierra solo en la próxima pasada.\n\n" + avisos[PARADO]

    if lanzamientos is not None and not estrenado(lanzamientos):
        print("::notice title=Despertador::Sin estrenar: aun no se han visto tres lanzamientos "
              "seguidos a una hora. La parada no se vigila todavia.")
    elif lanzamientos:
        print(f"Ultimo centinela lanzado desde fuera: {max(lanzamientos):%Y-%m-%d %H:%M} UTC")
    for titulo in avisos:
        print(f"::warning title=Despertador::{titulo}")

    abiertos = {
        i["title"]: i["number"]
        for i in json.loads(_gh(
            "issue", "list", "--repo", repo, "--label", ETIQUETA,
            "--state", "open", "--json", "number,title",
        ))
    }
    abrir, cerrar = cambios(avisos, abiertos)
    if abrir:
        _gh("label", "create", ETIQUETA, "--repo", repo, "--color", "D73A4A",
            "--description", "El despertador de Cloudflare", "--force")
    for titulo in abrir:
        print("Abierto:", _gh("issue", "create", "--repo", repo, "--title", titulo,
                              "--label", ETIQUETA, "--body", avisos[titulo]).strip())
    for numero in cerrar:
        _gh("issue", "close", str(numero), "--repo", repo, "--comment",
            f"✅ {ahora:%Y-%m-%d %H:%M} UTC: ya está bien. Cierro el aviso.")
        print(f"Cerrado: #{numero}")

    # En rojo solo lo que hay que mirar hoy; la llave avisa con su Issue.
    if PARADO in avisos or NO_COMPROBADO in avisos:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
