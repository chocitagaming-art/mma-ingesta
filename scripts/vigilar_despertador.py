"""¿Sigue en marcha el despertador de Cloudflare? Lo pregunta monitor.yml.

POR QUE. Desde sola-2 (dic-2026) el Worker de `despertador/` lanza el centinela
y el vigilante cada hora. Si se para (llave caducada, Worker borrado), nada
falla: se vuelve sin avisar al reloj de GitHub, que sirve los crons de 1 a 3
veces al dia. Un reloj muerto no avisa de si mismo, asi que se mira desde fuera.

QUE MIRA, por separado: el ultimo centinela y el ultimo vigilante lanzados por el
Worker. Mas de 3 h sin uno nuevo, contadas desde ese lanzamiento o desde
DESPLEGADO (lo mas reciente), es que esta parado; tambien si nunca ha funcionado.
Da igual como acabara el run: mientras un centinela duerme los demas salen en
`cancelled`, y eso tambien prueba que el despertador los lanzo.

COMO DISTINGUE LOS DEL WORKER de los lanzados a mano: por el minuto. Los dos son
`workflow_dispatch` de la misma cuenta, pero el Worker siempre lanza a la misma
hora (llegan a los 56 s). Uno a mano solo cuenta si cae en esos diez minutos, y
un ensayo (`[ENSAYO]` en el titulo del run) nunca: el Worker no lanza ensayos.

SI LA API NO CONTESTA abre su propio aviso, «no se ha podido comprobar», que no
dice «parado» ni cierra los de parado.

Un Issue por problema (etiqueta `despertador`), aparte del de la web: GitHub manda
el correo al ABRIR un Issue, no al comentar, y el de la llave dura semanas. Solo
cierra los titulos que abre el mismo. El ensayo tiene el suyo y no toca los demas.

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
VIGILANTE = "live-watchdog.yml"
ETIQUETA = "despertador"

# Cuando se desplego el Worker que lanza el centinela y el vigilante, en UTC, p. ej.
# datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc). None, o una hora que no ha
# llegado = la parada no se vigila. SE PONE AL HACER `npx wrangler deploy`.
DESPLEGADO: datetime | None = datetime(2026, 12, 14, 20, 20, tzinfo=timezone.utc)

# El dia que caduca la llave GITHUB_DISPATCH_TOKEN. AL RENOVARLA, CAMBIAR ESTO.
CADUCA_LLAVE = date(2027, 3, 9)
DIAS_DE_AVISO = 14

SILENCIO_MAXIMO = timedelta(hours=3)
# En que minutos de la hora lanza el Worker cada uno (planDeDisparos, worker.js).
MINUTOS_DEL_WORKER = {CENTINELA: range(0, 10), VIGILANTE: range(40, 50)}

PARADO = {
    CENTINELA: "🔴 Despertador parado: el centinela no arranca a su hora",
    VIGILANTE: "🔴 Despertador parado: el vigilante no arranca a su hora",
}
RENOVAR = "🟠 Despertador: hay que renovar la llave de GitHub"
NO_COMPROBADO = "🟠 Despertador: no se ha podido comprobar si sigue en marcha"
ENSAYO = "🧪 ENSAYO del despertador: no pasa nada"
GESTIONADOS = {*PARADO.values(), RENOVAR, NO_COMPROBADO, ENSAYO}

# Que hacer a mano mientras tanto. El reloj de GitHub sigue, pero pocas veces al dia.
A_MANO = {
    CENTINELA: (
        "si hoy hay velada, lanza tú el centinela cuando falten menos de 5 h para que "
        "empiece (antes no hace nada): él espera y arranca el directo 15 min antes.\n\n"
        f"`gh workflow run {CENTINELA} -R chocitagaming-art/mma-ingesta`\n\n"
        "Hazlo pasado el minuto 10 de la hora: del :00 al :09 esta alarma lo tomaría "
        "por uno del despertador."
    ),
    VIGILANTE: (
        "durante una velada, lanza tú el vigilante una vez por hora: si el directo no "
        "está grabando, lo relanza.\n\n"
        f"`gh workflow run {VIGILANTE} -R chocitagaming-art/mma-ingesta`\n\n"
        "Hazlo fuera de los minutos :40 a :49: en esos, esta alarma lo tomaría por uno "
        "del despertador."
    ),
}


def revisar(
    lanzamientos: dict[str, list[datetime] | None],
    ahora: datetime,
    desplegado: datetime | None,
) -> dict[str, str]:
    """{titulo: cuerpo} de lo que va mal. Una lista en `None` = la API no contesto."""
    avisos: dict[str, str] = {}
    if desplegado is not None and desplegado <= ahora:
        for workflow, titulo in PARADO.items():
            runs = lanzamientos[workflow]
            if runs is None:
                avisos[NO_COMPROBADO] = (
                    "La API de GitHub no ha contestado tras tres intentos. **No significa "
                    "que esté parado**, solo que no se sabe. Se cierra solo en cuanto "
                    "conteste; si sigue abierto al cabo de unas horas, mira githubstatus.com "
                    "y el registro del paso «Vigilar el despertador»."
                )
                continue
            suyos = [d for d in runs if d.minute in MINUTOS_DEL_WORKER[workflow]]
            ultimo = max([desplegado, *suyos])
            if ahora - ultimo > SILENCIO_MAXIMO:
                desde = "lanzó el último" if ultimo in suyos else "se desplegó y no ha lanzado ninguno"
                avisos[titulo] = (
                    f"El despertador tiene que lanzar `{workflow}` cada hora, y {desde} el "
                    f"{ultimo:%Y-%m-%d %H:%M} UTC.\n\n"
                    "**Qué mirar:** el Worker `mma-despertador` en el panel de Cloudflare "
                    "(Logs). Un 401 es la llave de GitHub: caducada, borrada o mal pegada.\n\n"
                    f"**Mientras tanto,** {A_MANO[workflow]}"
                )
    quedan = (CADUCA_LLAVE - ahora.date()).days
    if quedan <= DIAS_DE_AVISO:
        cuando = f"caduca en {quedan} días" if quedan > 0 else "ya ha caducado o caduca hoy"
        avisos[RENOVAR] = (
            f"La llave `GITHUB_DISPATCH_TOKEN` {cuando} ({CADUCA_LLAVE:%d-%m-%Y}). Sin ella el "
            "despertador no lanza nada.\n\n"
            "Pasos en la cabecera de `despertador/wrangler.toml`: crear otra llave y guardarla "
            "con `wrangler secret put`. Después, pon la fecha nueva en `CADUCA_LLAVE`, en "
            "`scripts/vigilar_despertador.py`, y súbela a `main`: este aviso se cierra solo."
        )
    return avisos


def cambios(avisos: dict[str, str], abiertos: dict[str, int]) -> tuple[list[str], list[int]]:
    """(titulos que abrir, numeros que cerrar), dados los Issues ya abiertos."""
    abrir = [t for t in avisos if t not in abiertos]
    siguen = set(avisos) | (set(PARADO.values()) if NO_COMPROBADO in avisos else set())
    return abrir, [n for t, n in abiertos.items() if t in GESTIONADOS - siguen]


def _gh(*args: str) -> str:
    return subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout


def leer_lanzamientos(repo: str, workflow: str) -> list[datetime] | None:
    ruta = f"repos/{repo}/actions/workflows/{workflow}/runs?event=workflow_dispatch&per_page=100"
    for intento in range(3):
        if intento:
            time.sleep(10)
        try:
            runs = json.loads(_gh("api", ruta))["workflow_runs"]
            return [
                datetime.fromisoformat(r["created_at"]) for r in runs
                if not (r.get("display_title") or "").startswith("[ENSAYO]")
            ]
        except subprocess.CalledProcessError as e:
            print(f"{workflow}, intento {intento + 1}: {e.stderr.strip()}", file=sys.stderr)
        except (ValueError, KeyError, TypeError) as e:
            print(f"{workflow}, intento {intento + 1}: respuesta rara ({e!r})", file=sys.stderr)
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description="Vigila el despertador de Cloudflare.")
    ap.add_argument(
        "--fingir-parado", action="store_true",
        help="ENSAYO: abre solo el aviso de ensayo, como si llevase 4 h sin lanzar",
    )
    args = ap.parse_args()

    repo = os.environ["REPO"]
    ahora = datetime.now(timezone.utc)
    if args.fingir_parado:
        fingido = revisar(dict.fromkeys(PARADO, []), ahora, ahora - timedelta(hours=4))
        avisos = {ENSAYO: (
            "**ENSAYO: no pasa nada.** Si te ha llegado el correo, la alarma funciona. Se "
            "cierra solo en la próxima pasada normal. El de verdad diría esto:\n\n---\n\n"
            + fingido[PARADO[CENTINELA]]
        )}
    elif DESPLEGADO is None or DESPLEGADO > ahora:
        print("::notice title=Despertador::Sin desplegar (DESPLEGADO): la parada no se vigila.")
        avisos = revisar({}, ahora, None)
    else:
        avisos = revisar({w: leer_lanzamientos(repo, w) for w in PARADO}, ahora, DESPLEGADO)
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
    if args.fingir_parado:
        cerrar = []  # el ensayo no ha comprobado nada: no puede dar nada por arreglado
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
    if set(avisos) - {RENOVAR}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
