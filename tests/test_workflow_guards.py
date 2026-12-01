"""Los guards anti-duplicado de los workflows del directo, leidos del YAML.

POR QUE ESTE FICHERO EXISTE. Nada en toda la suite lee un `.github/workflows/`:
`test_live_watchdog.py` y `test_live_sentinel.py` prueban las funciones puras de
Python, y la decision de disparar o no disparar vive entera en el YAML. Antes de
esto la unica red era `actionlint`, que valida sintaxis, tipos de expresion y
referencias a `steps.<id>` — pero no sabe nada de lo que significa un jq ni de
si dos dispatches viven en el mismo paso. Y el `if:` de un job no se puede
ensayar de verdad sin fusionar a main, asi que el fallo se descubre en directo.

LO QUE SE ROMPIO Y ESTO IMPIDE QUE VUELVA (noche del UFC 330, 15-ago-2026):

1. EL JQ CIEGO. Los dos guards contaban `status == "in_progress" or "queued"`.
   El relevo que la concurrency de GitHub deja esperando NO se reporta como
   'queued' sino como 'pending', asi que era invisible. El watchdog 31909928211
   imprimio a las 21:37:19Z "runs del bucle vivos: 1" habiendo DOS runs sin
   terminar: A=31908915442 en curso y B=31908916644, que estuvo 3h36 en
   'pending' (creado 21:15:06Z, arranco 00:51:28Z). Contar 1 en vez de 0 fue lo
   unico que evito que el watchdog disparase un rescate y EXPULSARA al relevo —
   que es exactamente como se perdio la velada del 11-jul-2026. De los seis
   status posibles solo 'completed' es terminal, asi que el guard correcto
   pregunta por lo terminal: `select(.status != "completed")`.

2. EL RESCATE A CIEGAS DE LA CAPTURA. `live-watchdog.yml` comprobaba los bucles
   vivos y luego disparaba, en el MISMO paso, el bucle Y la captura cruda. La
   captura nunca se miraba. `capture-live-samples.yml` tiene su propio grupo de
   concurrency, asi que ese disparo extra expulsaba a la captura B — la noche
   del UFC 330, A=31908917812 y B=31908919300 (3h26 en 'pending'). La captura
   cruda es el unico plan B: si se pierde, la serie de la velada no se
   reconstruye desde ningun sitio. Por eso ahora son dos pasos con dos guards.

3. LA ALARMA AMORDAZADA (anadido el 16-ago-2026, seccion 4 de este fichero).
   Las autocancelaciones del centinela abrian un Issue de fallo cada hora de
   velada y ese Issue tapaba el canal entero: el #32 estuvo abierto de las
   19:18:17Z a las 21:15:23Z del 15-ago, es decir las dos horas justas antes
   del UFC 330. `notify-on-failure.yml` ya no avisa de esos 'cancelled', y
   distingue el caso comparando `github.event.workflow_run.path` con la ruta
   del fichero del centinela. Esa comparacion es una cadena literal escrita a
   mano en un YAML: si alguien renombra el fichero, o cambia el `name:` con el
   que este workflow esta vigilado, el arreglo deja de casar SIN QUE NADA
   FALLE. La seccion 4 es lo unico que ata ese cabo.

Estos tests leen el YAML; solo la seccion 7 ejecuta el `run` de dos pasos, con
un `gh` falso. No tocan la red ni la base de datos.
"""

from __future__ import annotations

import itertools
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

RAIZ = Path(__file__).resolve().parents[1]
WORKFLOWS = RAIZ / ".github" / "workflows"

WATCHDOG = WORKFLOWS / "live-watchdog.yml"
SENTINEL = WORKFLOWS / "live-sentinel.yml"
NOTIFY = WORKFLOWS / "notify-on-failure.yml"
CAPTURA = WORKFLOWS / "capture-live-samples.yml"

# Los dos ficheros que deciden si se dispara un run del directo.
CON_GUARD = [WATCHDOG, SENTINEL]

# El recuento correcto, byte a byte. Se compara literal a proposito: si alguien
# lo reescribe "equivalente" tiene que pasar por aqui y leer el porque.
JQ_BUENO = 'select(.status != "completed")'

# El recuento ciego que costo la noche del 15-ago. Ni rastro de el.
JQ_CIEGO = 'select(.status == "in_progress"'


def _pasos(fichero: Path) -> list[dict]:
    """Los pasos del unico job del workflow, ya parseados."""
    datos = yaml.safe_load(fichero.read_text(encoding="utf-8"))
    jobs = datos["jobs"]
    assert len(jobs) == 1, f"{fichero.name} ya no tiene un unico job"
    (job,) = jobs.values()
    return job["steps"]


def _paso_con_id(fichero: Path, step_id: str) -> dict:
    for paso in _pasos(fichero):
        if paso.get("id") == step_id:
            return paso
    raise AssertionError(f"{fichero.name} no tiene ningun paso con id '{step_id}'")


def _pasos_que_disparan(fichero: Path, workflow: str) -> list[dict]:
    """Pasos cuyo `run` hace `gh workflow run <workflow>`."""
    return [
        paso
        for paso in _pasos(fichero)
        if f"gh workflow run {workflow}" in paso.get("run", "")
    ]


def _unico_paso_que_dispara(fichero: Path, workflow: str) -> dict:
    """El unico paso que relanza ese workflow, y falla claro si hay mas de uno.

    Que haya dos es el sintoma exacto de que alguien ha vuelto a fusionar los
    dispatches: el paso del bucle acaba disparando tambien la captura.
    """
    pasos = _pasos_que_disparan(fichero, workflow)
    nombres = [p.get("name", "(sin nombre)") for p in pasos]
    assert len(pasos) == 1, (
        f"{fichero.name} deberia relanzar {workflow} desde UN unico paso, "
        f"y lo hace desde {len(pasos)}: {nombres}"
    )
    return pasos[0]


# ------------------------------------------------- 1. el jq que ve el 'pending'


@pytest.mark.parametrize("fichero", CON_GUARD, ids=lambda f: f.name)
def test_ningun_guard_usa_el_recuento_ciego(fichero: Path):
    """EL FALLO DEL 15-AGO. `in_progress or queued` no ve el relevo en cola,
    que GitHub reporta como 'pending'. El bucle B del UFC 330 estuvo 3h36
    invisible para este jq."""
    texto = fichero.read_text(encoding="utf-8")
    codigo = "\n".join(
        linea for linea in texto.splitlines() if not linea.lstrip().startswith("#")
    )
    assert JQ_CIEGO not in codigo, (
        f"{fichero.name} ha vuelto al recuento ciego. Un run 'pending' no se "
        "cuenta como vivo y el siguiente dispatch lo EXPULSA (11-jul-2026)."
    )


@pytest.mark.parametrize("fichero", CON_GUARD, ids=lambda f: f.name)
def test_todo_guard_cuenta_lo_no_terminal(fichero: Path):
    """'completed' es el UNICO status terminal de los seis que devuelve la API.
    Preguntar por el es lo unico que no deja fuera un estado nuevo."""
    assert JQ_BUENO in fichero.read_text(encoding="utf-8"), (
        f"{fichero.name} deberia contar los runs vivos con {JQ_BUENO!r}."
    )


@pytest.mark.parametrize("fichero", CON_GUARD, ids=lambda f: f.name)
def test_ningun_guard_filtra_por_antiguedad(fichero: Path):
    """SIN `--created`, y es deliberado. La edad de un run vivo es cola mas
    ejecucion: el bucle B nacio a las 21:15:06Z y murio a las 04:47:58Z, 7h32
    de edad estando vivo. Un filtro de 6 h lo habria hecho invisible desde las
    03:15Z — la misma ceguera que este guard viene a quitar, por la puerta de
    atras. Quien mata a un run atascado es el `timeout-minutes: 300` del bucle,
    no un filtro aqui."""
    codigo = "\n".join(
        linea
        for linea in fichero.read_text(encoding="utf-8").splitlines()
        if not linea.lstrip().startswith("#")
    )
    assert "--created" not in codigo, (
        f"{fichero.name} ha ganado un filtro de antiguedad en el guard. Lee el "
        "comentario del paso: vuelve a cegar el recuento sin proteger de nada."
    )


# ------------------------------- 2. bucle y captura, dos pasos y dos recuentos


# LOS SEIS TESTS DE ESTA SECCION SE PARAMETRIZAN SOBRE LOS DOS FICHEROS
# (17-ago-2026). Hasta hoy solo miraban el watchdog, y por eso el centinela
# arrastraba el MISMO fallo 2 sin que nada se pusiera en rojo: disparaba sus
# cuatro dispatches (2 bucles + 2 capturas) bajo un unico `if` que solo miraba
# el recuento de bucles.
#
# El centinela llega ahi por un camino MAS ancho que el del watchdog y sin
# necesitarlo para nada: `scripts/live_sentinel.py` mantiene hay_evento=true
# con dormir_segundos=0 durante TODA la velada, asi que cada cron horario
# atraviesa el guard mientras la velada corre. La noche del UFC 330 el run
# 31906263470 llego al guard 12 s despues de arrancar y se salvo solo porque
# conto un bucle vivo; con los bucles muertos y una captura viva habria hecho
# los cuatro dispatches y expulsado a la captura B.


@pytest.mark.parametrize("fichero", CON_GUARD, ids=lambda f: f.name)
def test_todo_guard_cuenta_las_capturas_vivas_antes_de_disparar(fichero: Path):
    """Hasta el 16-ago-2026 el rescate disparaba la captura sin haberla mirado
    nunca, y expulsaba a la captura B en cola."""
    guard_cap = _paso_con_id(fichero, "guard_cap")
    assert "capture-live-samples.yml" in guard_cap["run"]
    assert JQ_BUENO in guard_cap["run"]


@pytest.mark.parametrize("fichero", CON_GUARD, ids=lambda f: f.name)
def test_bucle_y_captura_se_disparan_en_pasos_distintos(fichero: Path):
    """EL NUCLEO DEL FALLO 4. Los dos dispatches vivian en un solo paso con un
    solo `if`, asi que la captura se lanzaba con el permiso del recuento del
    bucle. Cada uno necesita su propio guard, y un `if:` de paso no puede
    decidir por comando: tienen que ser dos pasos."""
    bucle = _unico_paso_que_dispara(fichero, "live-event-loop.yml")
    captura = _unico_paso_que_dispara(fichero, "capture-live-samples.yml")

    assert bucle["name"] != captura["name"], (
        "bucle y captura han vuelto al mismo paso: la captura se estaria "
        "disparando con el recuento del bucle y expulsaria al relevo en cola."
    )


@pytest.mark.parametrize("fichero", CON_GUARD, ids=lambda f: f.name)
def test_cada_dispatch_cuelga_de_su_propio_recuento(fichero: Path):
    """El `if` de cada paso tiene que nombrar SU guard. Es lo que impide que
    dentro de seis meses alguien vuelva a mezclarlos."""
    bucle = _unico_paso_que_dispara(fichero, "live-event-loop.yml")
    captura = _unico_paso_que_dispara(fichero, "capture-live-samples.yml")

    assert "steps.guard.outputs.vivos == '0'" in bucle["if"]
    assert "steps.guard_cap.outputs.vivas" not in bucle["if"]

    assert "steps.guard_cap.outputs.vivas == '0'" in captura["if"]
    assert "steps.guard.outputs.vivos" not in captura["if"]


@pytest.mark.parametrize("fichero", CON_GUARD, ids=lambda f: f.name)
def test_los_dos_disparos_solo_ocurren_si_el_recuento_dio_cero(fichero: Path):
    """A prueba de fallos por construccion: si un guard se salta o revienta, su
    output es cadena vacia, que NO es '0', asi que no se dispara nada. La
    asimetria manda: no rescatar cuesta un email, rescatar de mas cuesta la
    velada entera y no se recupera."""
    for paso in (
        _unico_paso_que_dispara(fichero, "live-event-loop.yml"),
        _unico_paso_que_dispara(fichero, "capture-live-samples.yml"),
    ):
        assert "== '0'" in paso["if"], paso["name"]
        assert "inputs.dry_run != true" in paso["if"], paso["name"]


@pytest.mark.parametrize("fichero", CON_GUARD, ids=lambda f: f.name)
def test_el_plan_b_sobrevive_a_un_fallo_del_paso_del_bucle(fichero: Path):
    """`!cancelled()` en vez del `success()` implicito de Actions. Si el
    dispatch del bucle falla, la captura cruda es MAS necesaria, no menos: es
    el unico plan B. Y en el paso del bucle, por simetria, para que un fallo
    del guard nuevo de la captura no se lleve por delante el disparo que ya
    funcionaba antes.

    En el centinela esto es MAS grave que en el watchdog: si un 500 de la API
    en el guard nuevo dejara el lanzamiento del bucle en skipped, no se
    perderia un rescate, se perderia la velada entera desde el minuto cero."""
    for paso in (
        _unico_paso_que_dispara(fichero, "live-event-loop.yml"),
        _unico_paso_que_dispara(fichero, "capture-live-samples.yml"),
    ):
        assert "!cancelled()" in paso["if"], paso["name"]


def test_el_centinela_no_lanza_nada_si_el_sueno_no_termino_bien():
    """LO QUE EL WATCHDOG NO NECESITA Y EL CENTINELA SI. El watchdog no duerme;
    este se pasa hasta 5 h dormido antes de disparar.

    Mientras los pasos de lanzamiento llevaban el `success()` implicito de
    Actions, un fallo del paso del sueno los dejaba en skipped y no pasaba nada.
    Al ponerles `!cancelled()` —necesario para que un 500 en el guard nuevo no
    se lleve la velada por delante— esa proteccion desaparece: un sueno que
    revienta pasaria a lanzar la velada hasta CINCO HORAS antes de tiempo, con
    un bucle A de 185 min que se habria muerto antes de la primera campana.

    Por eso los dos pasos exigen a mano que el sueno haya salido bien."""
    for workflow in ("live-event-loop.yml", "capture-live-samples.yml"):
        condicion = _unico_paso_que_dispara(SENTINEL, workflow)["if"]
        assert "steps.dormir.outcome == 'success'" in condicion, (
            f"el paso que dispara {workflow} ya no comprueba el sueno: con "
            "`!cancelled()` puesto, un fallo del sueno lanzaria la velada antes "
            "de tiempo."
        )
    # Y el paso del sueno tiene que seguir teniendo ese id, o la condicion de
    # arriba es una referencia a la nada — que actionlint SI caza, pero solo si
    # nadie la borra junto con el id.
    assert _paso_con_id(SENTINEL, "dormir")["run"].strip().endswith('sleep "$SEG"')


def test_el_centinela_no_mete_el_plan_en_un_literal_de_shell():
    """El JSON del plan lleva el `nombre` de la velada, sacado de la BD. Metido
    en `PLAN='<json>'`, un nombre con apostrofo (O'Malley) parte el literal y el
    paso revienta — o peor, inyecta. Los valores viajan por `env:` desde outputs
    del paso `plan`, que es lo que ademas permitio partir el lanzamiento en dos.

    Se ignoran los comentarios: el porque de esto vive en uno de ellos."""
    codigo = "\n".join(
        linea
        for linea in SENTINEL.read_text(encoding="utf-8").splitlines()
        if not linea.lstrip().startswith("#")
    )
    assert "PLAN='" not in codigo, (
        "live-sentinel.yml vuelve a meter el JSON del plan en un literal de "
        "shell entre comillas simples."
    )


# ------------------------------------------------- 3. que el ensayo pruebe algo


@pytest.mark.parametrize("fichero", CON_GUARD, ids=lambda f: f.name)
def test_los_dos_recuentos_se_ejecutan_tambien_en_ensayo(fichero: Path):
    """Un `dry_run` fuera de velada devolvia SIN_VELADA y se saltaba TODO: el
    `gh run list` no llegaba a ejecutarse ni una vez y el run salia verde en
    40 s sin haber probado nada. Un error de comillas en el jq habria pasado el
    ensayo tan campante."""
    for step_id in ("guard", "guard_cap"):
        condicion = _paso_con_id(fichero, step_id)["if"]
        assert "inputs.dry_run == true" in condicion, (
            f"{fichero.name}: el paso '{step_id}' vuelve a saltarse en ensayo, "
            "asi que el ensayo no prueba el recuento."
        )


def test_el_estado_fingido_solo_se_obedece_en_ensayo():
    """`simular_estado` es una palanca que altera el diagnostico en el camino
    critico de la noche de velada. La guarda es que solo vale con
    dry_run=true: un despiste al rellenar el formulario no puede convertir un
    ensayo en un rescate de verdad."""
    wd = _paso_con_id(WATCHDOG, "wd")
    assert '[ -n "$SIMULAR" ] && [ "$DRY_RUN" = "true" ]' in wd["run"]


def test_un_caido_fingido_no_manda_email():
    """Un simulacro no puede ser indistinguible de la alarma real. Al reves si:
    un CAIDO de verdad sigue fallando en rojo aunque el run se haya lanzado
    como ensayo."""
    ultimo = _pasos(WATCHDOG)[-1]
    assert "exit 1" in ultimo["run"], "el paso que falla en rojo ya no es el ultimo"
    assert "steps.wd.outputs.estado == 'CAIDO'" in ultimo["if"]
    assert "steps.wd.outputs.simulado != 'true'" in ultimo["if"]


# ------------------ 4. la excepcion del centinela dentro de notify-on-failure
#
# POR QUE HAY QUE VIGILAR ESTO Y NO OTRA COSA. El `if:` de un job disparado por
# `workflow_run` SOLO se evalua desde la rama por defecto, asi que no existe
# forma de ensayarlo: se estrena en produccion, la noche de la velada, que es
# justo cuando importa. Y encima la excepcion del centinela cuelga de dos
# cadenas literales escritas a mano —la ruta del fichero y el `name:` con el
# que esta vigilado—, que es la clase de dato que se desincroniza sin que nada
# se ponga en rojo. Los dos modos de fallo, dichos claro:
#
#   * Se renombra el FICHERO live-sentinel.yml y no se tocan los dos `if:`:
#     vuelve el Issue falso cada sabado de velada. Ruidoso, pero se ve.
#   * Se cambia el `name:` del centinela y no se toca la lista de vigilados de
#     notify-on-failure.yml: entonces este workflow deja de dispararse por el
#     centinela ENTERO, y un fallo de verdad de "Hay velada?" (Neon caido,
#     cambio de esquema) sale en rojo sin que lo lea nadie hasta el lunes. Ese
#     agujero es exactamente el que se tapo el 1-ago-2026 metiendolo en la
#     lista. Este es el modo silencioso, y el caro.
#
# Se comprueba contra el YAML de verdad, no contra una copia de las cadenas.


RUTA_EN_EL_IF = re.compile(r"workflow_run\.path\s*==\s*'([^']*)'")
NEGACION = re.compile(r"&&\s*!\s*\(")


def _yaml(fichero: Path) -> dict:
    return yaml.safe_load(fichero.read_text(encoding="utf-8"))


def _condicion(fichero: Path, job: str) -> str:
    """El `if:` de un job, con los saltos del bloque plegado hechos espacios.

    El `if:` de `notify` es un `>-` de varias lineas y YAML conserva sus `\\n`
    (las lineas de continuacion van mas indentadas). Buscar subcadenas sin
    normalizar antes daria falsos negativos segun donde caiga el corte.
    """
    jobs = _yaml(fichero)["jobs"]
    assert job in jobs, f"{fichero.name} ya no tiene el job '{job}': {list(jobs)}"
    return " ".join(jobs[job]["if"].split())


def _rutas_comparadas(fichero: Path) -> dict[str, list[str]]:
    """Por cada job, las rutas de workflow que compara su `if:`."""
    return {
        nombre: RUTA_EN_EL_IF.findall(cuerpo.get("if", "") or "")
        for nombre, cuerpo in _yaml(fichero)["jobs"].items()
    }


def _vigilados(fichero: Path) -> list[str]:
    """Los `name:` de los workflows que disparan notify-on-failure."""
    datos = _yaml(fichero)
    # PyYAML es YAML 1.1, donde `on` es un booleano: la clave del bloque no es
    # la cadena "on" sino True. Se aceptan las dos por si algun dia se cambia
    # de parser y deja de pasar.
    disparadores = datos.get("on", datos.get(True))
    return disparadores["workflow_run"]["workflows"]


def test_la_excepcion_apunta_al_fichero_del_centinela_y_ese_fichero_existe():
    """EL CABO SUELTO DEL ARREGLO DEL 16-AGO. La ruta del `if:` es una cadena
    literal: si el fichero se renombra y la cadena no, la excepcion deja de
    casar y vuelve el Issue falso de cada velada."""
    esperada = SENTINEL.relative_to(RAIZ).as_posix()
    assert SENTINEL.is_file(), (
        f"no existe {esperada}. Si el centinela se ha renombrado, hay que "
        "cambiar la ruta en LOS DOS `if:` de notify-on-failure.yml."
    )

    rutas = _rutas_comparadas(NOTIFY)
    encontradas = sorted({r for lista in rutas.values() for r in lista})
    assert encontradas == [esperada], (
        f"notify-on-failure.yml compara contra {encontradas} y el centinela "
        f"vive en '{esperada}'."
    )


def test_los_dos_sitios_que_nombran_la_ruta_van_a_la_vez():
    """La ruta aparece DOS veces: en el `if:` de `notify` (que se calla) y en
    el de `centinela_autocancelado` (que deja el rastro). Cambiar solo una deja
    el peor de los dos mundos: ni Issue, ni ::notice."""
    esperada = SENTINEL.relative_to(RAIZ).as_posix()
    rutas = _rutas_comparadas(NOTIFY)

    for job in ("notify", "centinela_autocancelado"):
        assert rutas.get(job) == [esperada], (
            f"el job '{job}' de notify-on-failure.yml compara contra "
            f"{rutas.get(job)}, no contra ['{esperada}']."
        )


def test_el_centinela_sigue_vigilado_con_su_name_exacto():
    """EL MODO DE FALLO SILENCIOSO. La lista de `workflows:` casa por `name:`
    exacto. Si el titulo del centinela cambia y la lista no, notify-on-failure
    no se dispara por el y un fallo de verdad (no una autocancelacion) no abre
    ningun Issue. Es el agujero que se tapo el 1-ago-2026."""
    nombre = _yaml(SENTINEL)["name"]
    vigilados = _vigilados(NOTIFY)
    assert nombre in vigilados, (
        f"el `name:` del centinela es '{nombre}' y no esta en la lista de "
        "workflows vigilados de notify-on-failure.yml: sus fallos DE VERDAD "
        "ya no avisarian."
    )


def test_la_excepcion_solo_perdona_los_cancelled():
    """La excepcion tiene que seguir siendo del tamano exacto del problema. Un
    'failure' o un 'timed_out' del centinela son averias de las que hay que
    enterarse; solo el 'cancelled' es funcionamiento normal (el cron horario
    expulsa al run pendiente mientras otro duerme). Si alguien simplifica el
    `if:` quitando la comprobacion de la conclusion, el centinela se queda sin
    alarma para todo."""
    condicion = _condicion(NOTIFY, "notify")
    assert NEGACION.search(condicion), (
        "el `if:` de `notify` ya no niega nada: o se ha perdido la excepcion "
        "del centinela, o se ha reescrito de una forma que este test no sabe "
        "leer. Comprobalo a mano antes de tocar el test."
    )
    _, excepcion = NEGACION.split(condicion, maxsplit=1)
    assert "conclusion == 'cancelled'" in excepcion, (
        "la excepcion del centinela ya no mira la conclusion: estaria "
        "silenciando TAMBIEN sus 'failure' y 'timed_out'."
    )
    assert "workflow_run.path" in excepcion, (
        "la excepcion ya no mira de que workflow viene: estaria silenciando "
        "los 'cancelled' de todos los crons vigilados."
    )


def test_notify_sigue_avisando_de_los_tres_finales_malos():
    """'failure' no es el unico final malo (11-jul-2026: tres runs del bucle
    en 'cancelled' y ni un Issue). La excepcion del centinela recorta ese
    tercer caso para UN solo workflow, no para todos."""
    condicion = _condicion(NOTIFY, "notify")
    for final in ("failure", "timed_out", "cancelled"):
        assert f'"{final}"' in condicion, (
            f"'{final}' ha desaparecido de la lista de conclusiones que avisan."
        )


def test_la_premisa_de_la_excepcion_sigue_siendo_cierta():
    """POR QUE ES LEGITIMO CALLARSE UN 'cancelled' DEL CENTINELA: porque lo
    cancela su propia concurrency. Con `cancel-in-progress: false` el que
    duerme no se toca y el cancelado es siempre el que esperaba en la cola sin
    ejecutar ni un paso. Si algun dia se quita ese bloque o se pone en true,
    la premisa se cae y la excepcion pasa a tapar cancelaciones de verdad."""
    concurrencia = _yaml(SENTINEL)["concurrency"]
    assert concurrencia["cancel-in-progress"] is False, (
        "el centinela ha cambiado su concurrency. Con cancel-in-progress: true "
        "el cancelado seria el que duerme, y un 'cancelled' dejaria de ser "
        "inofensivo: hay que revisar la excepcion de notify-on-failure.yml."
    )


def test_el_rastro_de_la_autocancelacion_no_abre_issues():
    """A PROPOSITO, y conviene que se note al cambiarlo. Este job existe para
    que la excepcion no sea una venda: deja un ::notice y una linea en el
    resumen, pero NO manda correo (serian dos o tres por noche de velada, que
    es justo el ruido que se vino a quitar). Si algun dia se decide que la
    cancelacion REAL si avise, el dato ya esta calculado ahi; hay que borrar
    este test a sabiendas, no de refilon."""
    job = _yaml(NOTIFY)["jobs"]["centinela_autocancelado"]
    guion = " ".join(str(paso.get("run", "")) for paso in job["steps"])

    assert "gh issue create" not in guion and "gh issue comment" not in guion, (
        "el job del rastro ha empezado a abrir Issues. Es un camino que CREA "
        "cosas y que no se puede ensayar sin fusionar a main: leete el "
        "comentario de arriba antes de darlo por bueno."
    )
    assert job.get("continue-on-error") is True, (
        "el job del rastro puede tumbar el workflow que da TODAS las alarmas."
    )


# ------------------ 5. el cierre no puede cantar victoria sin haber cerrado
#
# ENCONTRADO EN LA REVISION DEL 16-AGO-2026, y es el mismo tipo de averia que
# todo este fichero persigue: silencio que parece exito.
#
# El script del job `cerrar` lleva `set -uo pipefail` pero NO `set -e`. Con el
# `gh issue close` suelto y un `echo "Issue #N cerrado."` detras, un fallo del
# `gh` (un 5xx de la API, rate limit, un token con permisos recortados) seguia
# de largo: el paso imprimia que habia cerrado y salia con 0. Y como el job
# lleva `continue-on-error: true`, el run entero se quedaba VERDE.
#
# MEDIDO ejecutando el script de HEAD con un `gh` de mentira que devuelve 502:
#   exit=0
#   gh: HTTP 502
#   Issue #42 cerrado.        <- mentira, el Issue seguia abierto
#
# Y un Issue que se queda abierto es exactamente la averia del Issue 16
# (1-ago) y la del #32 (15-ago): GitHub manda email al ABRIR, no al comentar,
# asi que el siguiente fallo de ese workflow habria sido un comentario mudo.
# Ahora el cierre se comprueba y deja un ::error si no ha salido.


def test_el_cierre_comprueba_que_el_gh_ha_funcionado():
    """El `gh issue close` no puede ir suelto seguido de un echo de exito: sin
    `set -e`, un fallo del `gh` sale con 0 y el paso miente en verde mientras
    el Issue sigue abierto amordazando el canal."""
    guion = _yaml(NOTIFY)["jobs"]["cerrar"]["steps"][0]["run"]

    assert "if gh issue close" in guion, (
        "el `gh issue close` del job `cerrar` ha vuelto a quedarse suelto. Sin "
        "`set -e`, si el `gh` falla el paso sale con 0, imprime que cerro y el "
        "Issue se queda abierto: el proximo fallo de ese workflow no manda "
        "email. Envuelvelo en un `if ... ; then ... else ... fi`."
    )
    assert "::error title=Relevo::" in guion, (
        "el cierre ya no deja constancia cuando falla. Con el "
        "`continue-on-error: true` del job, sin el `::error` no queda ni rastro."
    )


# ------------- 6. la prueba material del cierre de la captura cruda
#
# EL VOLCADO DEL SCOREBOARD NO ES PRUEBA DE NADA (revision del 16-ago-2026).
#
# `capture-live-samples.yml` cierra su propio Issue de fallo cuando un run sale
# en verde, pero solo si ademas hay PRUEBA MATERIAL de que se ha grabado algo:
# el que cierra no es el que abrio (el Issue es compartido), asi que un verde
# vacio podria apagar la alarma de una captura anterior que murio de verdad.
#
# El umbral era "al menos un fichero en samples/", y ese umbral lo cumple
# TAMBIEN el run que no captura nada: `poll_once` guarda el scoreboard ANTES de
# contar cuantos eventos trae, asi que la salida
# {"skipped": "no events in window"} deja UN fichero en samples/, no cero. Es
# medible en el propio incidente que motivo el guard: el run 31908919300 pidio
# una fecha vacia, no capturo ni un combate y aun asi subio un artifact de 1846
# bytes — el volcado del scoreboard. Con el umbral viejo, ese run habria cerrado
# el aviso de la captura A.
#
# Estos dos tests atan las dos mitades: que el guion excluye el scoreboard, y
# que la premisa (un run sin cartelera deja SOLO el scoreboard) sigue siendo
# cierta en el Python.


def _guion_del_cierre() -> str:
    for paso in _pasos(CAPTURA):
        if paso.get("name") == "Cerrar el aviso si la captura ha ido bien":
            return paso["run"]
    raise AssertionError("no esta el paso `Cerrar el aviso si la captura ha ido bien`")


def test_la_prueba_material_no_cuenta_el_volcado_del_scoreboard():
    """Contar `find samples -type f` a secas es contar siempre >= 1."""
    guion = _guion_del_cierre()

    assert "! -name '*-scoreboard.json'" in guion, (
        "el cierre de la captura ha vuelto a contar TODOS los ficheros de "
        "samples/. El volcado del scoreboard se guarda tambien cuando la "
        "ventana viene vacia, asi que ese recuento nunca da 0 y el guard deja "
        "de guardar: un run que no grabo la velada cierra el aviso de uno que "
        "murio de verdad. Cuenta solo los ficheros de evento."
    )
    assert "DE_CARTELERA" in guion and '"$DE_CARTELERA" -eq 0' in guion, (
        "la decision de cerrar tiene que colgar del recuento de ficheros de "
        "EVENTO, no del recuento total."
    )


def test_la_premisa_del_umbral_sigue_siendo_cierta(tmp_path, monkeypatch):
    """Un poll sin cartelera deja el scoreboard y NADA MAS; con cartelera deja
    ademas un `fightcenter-*` por evento, y lo deja SIN exigir combate en curso.

    Las dos mitades importan. Si algun dia `poll_once` dejara de guardar el
    scoreboard en el caso vacio, el umbral viejo volveria a valer y este test
    sobraria. Y si el `fightcenter` pasara a pedirse solo con `state == "in"`,
    el umbral nuevo dejaria el Issue abierto cada vez que la captura corriese
    entre combates: eso desgasta la alarma y hay que enterarse aqui."""
    from collections import Counter

    from scripts import capture_live_samples as captura

    def poll(scoreboard: dict, destino) -> list[str]:
        monkeypatch.setattr(
            captura, "_fetch_json",
            lambda sesion, url, params=None: (
                scoreboard if url == captura.SCOREBOARD_URL else {"ok": True}
            ),
        )
        destino.mkdir()
        captura.poll_once(None, destino, "20260821-20260822", Counter())
        return sorted(p.name for p in destino.iterdir())

    vacio = poll({"events": []}, tmp_path / "sin_cartelera")
    assert len(vacio) == 1 and vacio[0].endswith("-scoreboard.json"), (
        f"un poll sin cartelera tenia que dejar solo el scoreboard y dejo {vacio}"
    )

    # Card entero ya TERMINADO: ni una competicion en 'in'. Es el caso que el
    # umbral nuevo tiene que seguir dando por bueno.
    con_card = poll(
        {"events": [{"id": "600059185", "competitions": [
            {"id": "1", "status": {"type": {"state": "post"}}},
        ]}]},
        tmp_path / "con_cartelera",
    )
    de_evento = [n for n in con_card if not n.endswith("-scoreboard.json")]
    assert any("fightcenter-600059185" in n for n in de_evento), (
        "con una velada en la ventana tiene que quedar su `fightcenter-*` "
        f"aunque no haya ningun combate en curso, y quedo {con_card}"
    )


# Los cinco ficheros del directo se citan entre si constantemente y se mueven
# constantemente. Hasta el 17-ago-2026 esto solo vigilaba notify-on-failure, y
# por eso habia SEIS citas al centinela y al watchdog caducadas a la vez sin que
# nada se pusiera en rojo. Partir "Lanzar el directo" en dos las habria
# descolocado otra vez.
CITA_POR_LINEA = re.compile(
    r"(notify-on-failure|live-sentinel|live-watchdog|live-event-loop"
    r"|capture-live-samples)\.?y?m?l?:\d+"
)


def test_nadie_cita_notify_on_failure_por_numero_de_linea():
    """notify-on-failure.yml es el fichero que mas cambia (tres veces solo el
    16-ago-2026) y el que mas se cita desde otros workflows. Diez citas suyas
    por numero de linea estaban CADUCADAS a la vez: apuntaban a :45, :69,
    :78-88, :127, :133, :161 y :198 cuando el job `notify` esta en la :109, el
    `TITULO=` en la :187 y el job `cerrar` en la :294.

    Una cita caducada no rompe nada, y por eso es peligrosa: manda al que esta
    depurando por que no le llego un email al sitio equivocado, justo cuando
    tiene prisa. Se citan por NOMBRE de job o de paso, que sobrevive al
    siguiente commit."""
    culpables = []
    for fichero in sorted(WORKFLOWS.glob("*.yml")):
        for n, linea in enumerate(fichero.read_text(encoding="utf-8").splitlines(), 1):
            if CITA_POR_LINEA.search(linea):
                culpables.append(f"{fichero.name}:{n}: {linea.strip()}")

    assert not culpables, (
        "hay citas a notify-on-failure.yml por numero de linea, y caducan solas:\n"
        + "\n".join(culpables)
        + "\nCitalo por nombre: el job `notify`, el job `cerrar`, el paso "
        "`Abrir o comentar Issue de fallo`, su `on: workflow_run: workflows:`..."
    )


# ------------------------------------------- 7. el reintento de los dispatches
#
# Un `gh workflow run` que falla una vez (un 502 de la API, un corte de red del
# runner) dejaba la velada sin bucle o sin plan B: el centinela solo lanza una
# vez por velada y nadie vuelve a lanzar. Ahora cada dispatch pasa por una
# funcion de reintento: 3 intentos, y tras cada fallo una espera (15, 30 y 30 s)
# y un `gh run list` que mira si el dispatch "fallido" entro de verdad.
#
# POR QUE MIRAR ANTES DE REINTENTAR: si GitHub acepta el dispatch pero la
# respuesta se pierde, reintentar a ciegas mete uno de mas en el grupo de
# concurrency. Y si el `gh run list` falla, se reintenta igual: dentro de esta
# secuencia de dos disparos un dispatch de mas solo SUSTITUYE al pendiente por
# otro (el B expulsa al A' duplicado, o el B' al B). Lo que pierde la velada es
# quedarse SIN bucle, no un duplicado. Los tests de abajo lo comprueban sobre
# todas las combinaciones posibles.
#
# Estos tests SI ejecutan el `run` del paso, con bash y un `gh` y un `sleep`
# falsos definidos como funciones: no tocan la red ni GitHub. El `gh` falso
# lleva un MODELO del grupo de concurrency: uno en curso + un pendiente, y cada
# dispatch aceptado con alguien ya en curso EXPULSA al pendiente.

LANZAMIENTOS = {
    "live-event-loop.yml": "20",
    "capture-live-samples.yml": "120",
}
DURACION_A = "185"
DURACION_B = "120"
MARCA_INICIO = "# >>> reintento"
MARCA_FIN = "# <<< reintento"

# Respuestas del `gh workflow run` falso, una por intento:
#   ok       GitHub lo acepta y la respuesta llega         (sale 0)
#   perdida  GitHub lo acepta pero la respuesta se pierde  (sale 1)
#   rechazo  GitHub no lo acepta                           (sale 1)
# Cada dispatch (A o B, por su duracion) consume su propia cola; agotada, `ok`.
# El `gh run list` falso cuenta los runs vivos del modelo, segun MODO_LISTA:
#   ok | falla (siempre) | primera-falla (falla la primera vez y luego no).
_GH_FALSO = r"""
EN_CURSO=""; PENDIENTE=""; EXPULSADOS=0; DISPATCHES=0
gh() {
  if [ "$1 $2" = "workflow run" ]; then
    DISPATCHES=$((DISPATCHES + 1))
    echo "gh $*" >> "$LOG"
    local arg dur="" resp
    for arg in "$@"; do
      case "$arg" in duration_minutes=*) dur="${arg#duration_minutes=}" ;; esac
    done
    if [ "$dur" = "$DUR_A" ]; then
      resp="${RESP_A%% *}"; RESP_A="${RESP_A#"$resp"}"; RESP_A="${RESP_A# }"
    else
      resp="${RESP_B%% *}"; RESP_B="${RESP_B#"$resp"}"; RESP_B="${RESP_B# }"
    fi
    [ -n "$resp" ] || resp=ok
    if [ "$resp" != rechazo ]; then
      if [ -z "$EN_CURSO" ]; then
        EN_CURSO="$dur"
      else
        [ -n "$PENDIENTE" ] && EXPULSADOS=$((EXPULSADOS + 1))
        PENDIENTE="$dur"
      fi
    fi
    [ "$resp" = ok ]
    return
  fi
  if [ "$1 $2" = "run list" ]; then
    echo "gh $*" >> "$LOG"
    # Only the step's own workflow is modelled. In production a count of any
    # other one (the sentinel itself is in progress) would read ">= 1" and take
    # a rejected A for "it got in": fail loudly instead of answering.
    local arg prev="" wf=""
    for arg in "$@"; do
      [ "$prev" = "-w" ] && wf="$arg"
      prev="$arg"
    done
    if [ "$wf" != "$WF_ESPERADO" ]; then
      echo "gh falso: run list de '$wf', el paso lanza '$WF_ESPERADO'" >&2
      return 98
    fi
    case "$MODO_LISTA" in
      falla) return 1 ;;
      primera-falla)
        if [ ! -e "$MARCA_LISTA" ]; then : > "$MARCA_LISTA"; return 1; fi ;;
    esac
    local vivos=0
    [ -n "$EN_CURSO" ] && vivos=$((vivos + 1))
    [ -n "$PENDIENTE" ] && vivos=$((vivos + 1))
    echo "$vivos"
    return 0
  fi
  echo "gh falso: llamada inesperada: $*" >&2
  return 99
}
sleep() { echo "sleep $*" >> "$LOG"; }
"""

_ESTADO_FINAL = (
    'trap \'echo "FIN rc=$? en_curso=$EN_CURSO pendiente=$PENDIENTE '
    'expulsados=$EXPULSADOS dispatches=$DISPATCHES" >> "$RESULTADOS"\' EXIT\n'
)


def _guion_del_paso(workflow: str) -> str:
    paso = _unico_paso_que_dispara(SENTINEL, workflow)
    guion = paso["run"].replace("${{ github.repository }}", "dueno/repo")
    assert "${{" not in guion, "el run tiene otra expresion que este test no sustituye"
    return guion


def _bash() -> str:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no hay bash en este equipo")
    return bash


def _entorno(tmp_path: Path, workflow: str) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "WF_ESPERADO": workflow,
        "A": DURACION_A,
        "B": DURACION_B,
        "DUR_A": DURACION_A,
        "NOMBRE": "UFC de prueba",
        "EVENT_ID": "42",
        "GITHUB_STEP_SUMMARY": (tmp_path / "resumen.md").as_posix(),
        "LOG": (tmp_path / "llamadas.log").as_posix(),
        "RESULTADOS": (tmp_path / "resultados.log").as_posix(),
        "MARCA_LISTA": (tmp_path / "marca-lista").as_posix(),
    }


def _ejecutar_paso(
    tmp_path: Path,
    workflow: str,
    resp_a: str = "",
    resp_b: str = "",
    modo_lista: str = "ok",
):
    """Ejecuta el `run` del paso que dispara `workflow` como lo haria Actions
    (`bash -e` con pipefail), con el `gh` falso de arriba."""
    entorno = _entorno(tmp_path, workflow)
    entorno.update(RESP_A=resp_a, RESP_B=resp_b, MODO_LISTA=modo_lista)
    proceso = subprocess.run(
        [_bash(), "-eo", "pipefail", "-c",
         _GH_FALSO + _ESTADO_FINAL + _guion_del_paso(workflow)],
        env=entorno,
        capture_output=True,
        text=True,
        timeout=60,
    )
    log = Path(entorno["LOG"])
    resumen = Path(entorno["GITHUB_STEP_SUMMARY"])
    lineas = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    escrito = resumen.read_text(encoding="utf-8") if resumen.exists() else ""
    estado = Path(entorno["RESULTADOS"]).read_text(encoding="utf-8").strip()
    return proceso, lineas, escrito, estado


def _dispatches(lineas: list[str]) -> list[str]:
    return [linea for linea in lineas if linea.startswith("gh workflow run")]


def _esperas(lineas: list[str]) -> list[str]:
    return [linea for linea in lineas if linea.startswith("sleep")]


@pytest.mark.parametrize("workflow", LANZAMIENTOS)
def test_sin_fallos_lanza_lo_mismo_que_antes_y_no_espera(tmp_path, workflow):
    """El reintento no cambia QUE se lanza: los dos dispatches, A y B, con sus
    mismos parametros, ninguna espera y ni un `gh run list` de mas."""
    proceso, lineas, escrito, estado = _ejecutar_paso(tmp_path, workflow)
    intervalo = LANZAMIENTOS[workflow]

    assert proceso.returncode == 0, proceso.stderr
    assert lineas == [
        f"gh workflow run {workflow} -R dueno/repo -f duration_minutes={DURACION_A} "
        f"-f interval_seconds={intervalo} -f dates=",
        f"gh workflow run {workflow} -R dueno/repo -f duration_minutes={DURACION_B} "
        f"-f interval_seconds={intervalo} -f dates=",
    ]
    assert "Directo lanzado" in escrito
    assert f"en_curso={DURACION_A} pendiente={DURACION_B}" in estado


@pytest.mark.parametrize("workflow", LANZAMIENTOS)
def test_dos_rechazos_se_reintentan_con_15_y_30_segundos(tmp_path, workflow):
    """Un tropiezo de la API no se lleva la velada: al tercer intento entra."""
    proceso, lineas, escrito, estado = _ejecutar_paso(
        tmp_path, workflow, resp_a="rechazo rechazo ok"
    )

    assert proceso.returncode == 0, proceso.stderr
    assert _esperas(lineas) == ["sleep 15", "sleep 30"]
    dispatches = _dispatches(lineas)
    assert len(dispatches) == 4, "3 intentos del A + 1 del B"
    assert f"duration_minutes={DURACION_A}" in dispatches[2]
    assert f"duration_minutes={DURACION_B}" in dispatches[3]
    assert "Directo lanzado" in escrito
    assert f"en_curso={DURACION_A} pendiente={DURACION_B} expulsados=0" in estado


@pytest.mark.parametrize("workflow", LANZAMIENTOS)
def test_tres_rechazos_de_todo_dejan_el_paso_en_rojo(tmp_path, workflow):
    """Tres intentos por dispatch y no mas, y el paso FALLA: un verde aqui seria
    mentir, y ademas el resumen no puede decir 'Directo lanzado'."""
    proceso, lineas, escrito, _ = _ejecutar_paso(
        tmp_path, workflow, resp_a="rechazo " * 9, resp_b="rechazo " * 9
    )

    assert proceso.returncode != 0
    assert len(_dispatches(lineas)) == 6, "3 intentos del A + 3 del B"
    assert _esperas(lineas) == ["sleep 15", "sleep 30", "sleep 30"] * 2
    assert "Directo lanzado" not in escrito
    assert "::error" in proceso.stdout


@pytest.mark.parametrize("workflow", LANZAMIENTOS)
def test_dispatch_aceptado_pero_respuesta_perdida_no_relanza(tmp_path, workflow):
    """EL RUN DOBLE QUE EL PARCHE DEL 29-NOV NO MIRABA. GitHub registra el A
    pero la respuesta no llega: el `gh run list` lo ve y el A no se repite."""
    proceso, lineas, escrito, estado = _ejecutar_paso(
        tmp_path, workflow, resp_a="perdida"
    )

    assert proceso.returncode == 0, proceso.stderr
    dispatches = _dispatches(lineas)
    assert len(dispatches) == 2, f"no tenia que repetir el A: {dispatches}"
    assert f"duration_minutes={DURACION_B}" in dispatches[1]
    # The count that said "it got in" has to be of THIS workflow and of the
    # runs that have not finished: counting the sentinel itself, or only the
    # in_progress ones, would decide on the wrong runs.
    recuentos = [linea for linea in lineas if linea.startswith("gh run list")]
    assert len(recuentos) == 1, recuentos
    assert f" -w {workflow} " in recuentos[0], recuentos[0]
    assert 'select(.status != "completed")' in recuentos[0], recuentos[0]
    assert f"en_curso={DURACION_A} pendiente={DURACION_B} expulsados=0" in estado
    assert "si entro" in proceso.stdout
    assert "Directo lanzado" in escrito


@pytest.mark.parametrize("workflow", LANZAMIENTOS)
def test_si_A_agota_intentos_igual_se_lanza_B_y_el_paso_sale_rojo(tmp_path, workflow):
    """Con `bash -e`, si el A agotaba sus intentos el B no se lanzaba nunca.
    Medio directo es mejor que ninguno, pero el paso tiene que salir en ROJO
    para que notify-on-failure avise."""
    proceso, lineas, escrito, estado = _ejecutar_paso(
        tmp_path, workflow, resp_a="rechazo rechazo rechazo"
    )

    assert proceso.returncode != 0
    dispatches = _dispatches(lineas)
    assert len(dispatches) == 4, "3 intentos del A + 1 del B"
    assert f"duration_minutes={DURACION_B}" in dispatches[3]
    assert f"en_curso={DURACION_B} pendiente= " in estado
    assert "::error" in proceso.stdout
    assert "Directo lanzado" not in escrito


@pytest.mark.parametrize("workflow", LANZAMIENTOS)
def test_run_list_que_falla_reintenta(tmp_path, workflow):
    """Si ni siquiera se puede contar, se reintenta igual: el duplicado que
    pueda salir lo expulsa el B, y quedarse sin bucle no tiene arreglo."""
    proceso, lineas, escrito, estado = _ejecutar_paso(
        tmp_path, workflow, resp_a="rechazo", modo_lista="falla"
    )

    assert proceso.returncode == 0, proceso.stderr
    assert len(_dispatches(lineas)) == 3, "2 intentos del A + 1 del B"
    assert f"en_curso={DURACION_A} pendiente={DURACION_B}" in estado
    assert "Directo lanzado" in escrito


def _palabras_de_un_dispatch() -> list[str]:
    """Todas las respuestas distintas que puede recibir UN dispatch en sus 3
    intentos. Lo que venga despues del primer `ok` no se consume nunca, asi que
    basta con: hasta dos fallos y un `ok`, o tres fallos (15 palabras)."""
    fallos = ("perdida", "rechazo")
    palabras = []
    for n in range(3):
        palabras += [" ".join((*p, "ok")) for p in itertools.product(fallos, repeat=n)]
    palabras += [" ".join(p) for p in itertools.product(fallos, repeat=3)]
    return palabras


@pytest.mark.parametrize("workflow", LANZAMIENTOS)
def test_cualquier_patron_de_fallos_acaba_en_A_mas_B_o_en_rojo(tmp_path, workflow):
    """LA PROPIEDAD QUE IMPORTA, sobre TODAS las combinaciones: los 3 intentos
    del A y los 3 del B, cada uno aceptado o rechazado y con la respuesta
    entregada o perdida, y el `gh run list` funcionando, fallando siempre o
    fallando solo la primera vez (15 x 15 x 3 = 675 casos).

    En todos, o el paso sale en ROJO (y avisa), o el grupo acaba exactamente
    con el A en curso y el B pendiente. Y si el `gh run list` funciona, nunca
    hay un run de mas que expulse a nadie: eso es el "run doble"."""
    guion = _guion_del_paso(workflow)
    entorno = _entorno(tmp_path, workflow)
    palabras = _palabras_de_un_dispatch()
    casos = [
        (resp_a, resp_b, modo)
        for modo in ("ok", "falla", "primera-falla")
        for resp_a in palabras
        for resp_b in palabras
    ]

    # Todo en UN bash, con un subshell por caso: arrancar un bash por caso
    # cuesta minutos en Windows. `paso` lleva su propio `set -eo pipefail`
    # porque el bash de fuera no puede llevarlo (el primer rojo lo pararia).
    cuerpo = ["paso() {", "set -eo pipefail", guion, "}"]
    for n, (resp_a, resp_b, modo) in enumerate(casos):
        cuerpo.append(
            f"( RESP_A='{resp_a}'; RESP_B='{resp_b}'; MODO_LISTA='{modo}'; "
            f"MARCA_LISTA=\"$MARCA_LISTA-{n}\"\n{_ESTADO_FINAL}paso ) > /dev/null 2>&1"
        )
    # A un fichero y no por `-c`: Windows corta la linea de ordenes a 32 KB.
    guion_casos = tmp_path / "casos.sh"
    # El `true` final: si no, el bash sale con el codigo del ultimo caso.
    guion_casos.write_text(_GH_FALSO + "\n".join(cuerpo) + "\ntrue\n", encoding="utf-8")
    proceso = subprocess.run(
        [_bash(), guion_casos.as_posix()],
        env=entorno,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert proceso.returncode == 0, proceso.stderr
    resultados = Path(entorno["RESULTADOS"]).read_text(encoding="utf-8").splitlines()
    assert len(resultados) == len(casos), proceso.stderr

    malos = []
    for (resp_a, resp_b, modo), linea in zip(casos, resultados):
        pares = linea.removeprefix("FIN ").split(" ")
        campos = dict(par.split("=", 1) for par in pares)
        caso = f"A=[{resp_a}] B=[{resp_b}] lista={modo}: {linea}"
        en_rojo = campos["rc"] != "0"
        bien = campos["en_curso"] == DURACION_A and campos["pendiente"] == DURACION_B
        if not (en_rojo or bien):
            malos.append(f"VERDE SIN A+B: {caso}")
        if modo == "ok" and campos["expulsados"] != "0":
            malos.append(f"RUN DOBLE con la lista sana: {caso}")
        if int(campos["dispatches"]) > 6:
            malos.append(f"mas de 3 intentos por dispatch: {caso}")

    assert not malos, f"{len(malos)} casos mal:\n" + "\n".join(malos[:20])


def test_la_funcion_de_reintento_es_la_misma_en_los_dos_pasos():
    """Son dos pasos (bucle y captura) y en Actions cada paso es su propio
    shell, asi que la funcion va copiada. Una copia que se arregla y la otra no
    es como se quedo ciego el guard de la captura hasta el 16-ago."""
    copias = []
    for workflow in LANZAMIENTOS:
        guion = _unico_paso_que_dispara(SENTINEL, workflow)["run"]
        assert guion.count(MARCA_INICIO) == 1 and guion.count(MARCA_FIN) == 1, (
            f"el paso que lanza {workflow} no tiene la funcion de reintento "
            f"entre '{MARCA_INICIO}' y '{MARCA_FIN}'"
        )
        copias.append(guion.split(MARCA_INICIO, 1)[1].split(MARCA_FIN, 1)[0])

    assert copias[0].strip(), "la funcion de reintento esta vacia"
    assert copias[0] == copias[1], (
        "las dos copias de la funcion de reintento han divergido: cambia las dos"
    )


# ------------------------------- 8. lo que el despertador de Cloudflare dispara
#
# `despertador/worker.js` (x-i11) lanza workflows de este repo por
# workflow_dispatch desde FUERA de GitHub, con su propio cron. Si alguien
# renombra un workflow, o le pone un input obligatorio, el Worker empieza a
# recibir 404 o 422 y nadie se entera hasta que falta un centinela un sabado.
# Y nunca puede nombrar al bucle ni a la captura: eso solo lo decide el
# centinela, despues de mirar si ya hay uno vivo.

WORKER = RAIZ / "despertador" / "worker.js"
NUNCA_DESDE_FUERA = {"live-event-loop.yml", "capture-live-samples.yml"}


def _workflows_que_nombra_el_worker() -> set[str]:
    codigo = "\n".join(
        linea
        for linea in WORKER.read_text(encoding="utf-8").splitlines()
        if not linea.lstrip().startswith(("//", "*", "/*"))
    )
    return set(re.findall(r"""["']([\w.-]+\.yml)["']""", codigo))


def test_el_despertador_nombra_justo_sus_tres_workflows():
    assert _workflows_que_nombra_el_worker() == {
        "live-sentinel.yml",
        "refresh-faceoffs.yml",
        "refresh-weighins.yml",
    }


def test_el_despertador_nunca_nombra_al_bucle_ni_a_la_captura():
    prohibidos = _workflows_que_nombra_el_worker() & NUNCA_DESDE_FUERA
    assert not prohibidos, (
        f"despertador/worker.js nombra {sorted(prohibidos)}. El bucle y la "
        "captura solo los lanza el centinela, tras contar los vivos: un "
        "dispatch de fuera EXPULSA al relevo en cola (11-jul-2026)."
    )


@pytest.mark.parametrize("workflow", sorted(
    {"live-sentinel.yml", "refresh-faceoffs.yml", "refresh-weighins.yml"}
))
def test_lo_que_despierta_el_worker_acepta_un_dispatch_sin_inputs(workflow):
    """El Worker manda `{"ref": "main"}` y nada mas."""
    assert workflow in _workflows_que_nombra_el_worker()
    fichero = WORKFLOWS / workflow
    assert fichero.is_file(), (
        f"el despertador lanza {workflow} y ese fichero ya no existe: "
        "renombralo tambien en despertador/worker.js y vuelve a desplegarlo."
    )
    datos = _yaml(fichero)
    disparadores = datos.get("on", datos.get(True))
    assert "workflow_dispatch" in disparadores, (
        f"{workflow} ya no acepta workflow_dispatch: el despertador recibiria un 422."
    )
    entradas = (disparadores["workflow_dispatch"] or {}).get("inputs") or {}
    obligatorias = [n for n, e in entradas.items() if (e or {}).get("required") is True]
    assert not obligatorias, (
        f"{workflow} tiene inputs obligatorios {obligatorias} y el despertador "
        "no manda ninguno."
    )
