"""Repositorio de live_fight_stats (migración 017, T3-A fase B).

Tabla APARTE de `fights`/`fight_stats` a propósito: el dato EN VIVO
(estado fino, asalto, reloj y stats provisionales de ESPN durante la
ventana de evento) vive aquí y NUNCA toca el flujo oficial de ufcstats
ni el dataset del modelo. Ver la cabecera de
db/migrations/017_live_fight_stats.sql.

A diferencia de fill_fight_result (COALESCE, el almacenado gana), aquí el
UPSERT pisa el estado vivo (asalto, reloj, estado fino): es dato vivo y la
última lectura es la buena. Las stats, en cambio, se MEZCLAN por lado
(`stats || EXCLUDED.stats`): un fetch parcial de un solo luchador actualiza
su lado sin borrar al rival (hallazgo 2), y un fetch NULL total conserva lo
ya mostrado. Una vez SELLADA (is_final), la fila es INMUTABLE: el DO UPDATE
lleva `WHERE NOT is_final`, así que ningún escritor solapado rezagado puede
pisar el total final bueno con números de mitad de pelea (hallazgo 4 y su
re-revisión: el sello protege el DATO, no solo el flag).

[n-20] Next to the two fighters, `stats` carries "pause" (bout stopped; written
by every upsert) and "judges" (cards; update_live_judges, the only write a
sealed row accepts). The samples of the film carry neither.
"""

from __future__ import annotations

import json

from psycopg2.extensions import connection as PgConnection

# Cuánto tiene que llevar sellada una pelea antes de volver a pedirla a ESPN.
#
# EL PROBLEMA, MEDIDO EL 9-ago-2026. El bucle sella el total segundos después
# de la campana, y ESPN sigue corrigiendo sus números minutos u horas más
# tarde. Comparando la última muestra del directo contra el acta de ufcstats:
#
#     evento 1063 (14 muestras, todas escritas HORAS después)  28/28 exactos
#     eventos con el bucle denso (lectura inmediata)           12/24
#
# Es decir: los números de ESPN son buenos; los congelamos demasiado pronto.
# Con esto, una pelea sellada se vuelve a pedir UNA vez pasadas estas horas y
# el sello se re-escribe con lo que ESPN diga ya en frío.
#
# Se auto-limita: cada re-lectura refresca `updated_at`, así que dentro de una
# ventana de bucle normal (~9 h entre los dos jobs) cada pelea se re-lee una o
# dos veces, no en cada pasada. Sin esto, quitar el sello costaría ~14.000
# peticiones HTTP de más por velada.
#
# ⚠️ Límite conocido: una pelea que termina cerca del final de la ventana no
# llega a re-leerse. No es grave — la consolidación del domingo tira de
# ufcstats, que es la fuente buena. Esto solo mejora el dato PROVISIONAL.
RESEAL_AFTER_HOURS = 2


def upsert_live_fight_stats(
    connection: PgConnection,
    fight_id: int,
    state: str,
    status_name: str | None,
    status_detail: str | None,
    period: int | None,
    display_clock: str | None,
    stats: dict[str, dict[str, int]] | None,
    is_final: bool = False,
    reseal_after_hours: int = RESEAL_AFTER_HOURS,
    pause: dict[str, str | int | None] | None = None,
) -> None:
    """Escribe/pisa la fila viva de una pelea (una fila por fight_id).

    pause [n-20]: {"reason", "round", "clock"} while the bout is stopped. It goes
    inside `stats` on EVERY pass, figures or not, because null is what erases the
    previous one.

    is_final: solo TRUE cuando el llamador confirmó stats FRESCAS de ambos
    lados en 'post' (ver _process_live_stats). Se guarda con OR sobre el valor
    almacenado: una vez sellado, ningún escritor posterior lo desella.

    El sello protege el DATO, no solo el flag: mientras está fresco, el
    DO UPDATE no entra y un escritor solapado rezagado no puede pisar el total
    bueno con números de mitad de pelea. Pasadas `reseal_after_hours`, en
    cambio, la puerta se abre a propósito UNA vez para recoger las correcciones
    que ESPN publica en frío (ver RESEAL_AFTER_HOURS). El escritor rezagado ya
    no es un riesgo a esas alturas: el evento hace horas que terminó."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO live_fight_stats
                (fight_id, state, status_name, status_detail, period,
                 display_clock, stats, is_final, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (fight_id) DO UPDATE SET
                -- 'post' pegajoso: una pelea terminada no vuelve a 'in' aunque
                -- un escritor solapado llegue con un scoreboard rezagado.
                state = CASE
                    WHEN live_fight_stats.state = 'post' THEN 'post'
                    ELSE EXCLUDED.state
                END,
                status_name = EXCLUDED.status_name,
                status_detail = EXCLUDED.status_detail,
                period = EXCLUDED.period,
                display_clock = EXCLUDED.display_clock,
                -- Merge por lado: el JSON entrante (aunque sea de un solo
                -- luchador) actualiza SU clave y conserva la del rival; NULL
                -- entrante deja intacto lo guardado.
                stats = COALESCE(live_fight_stats.stats, '{}'::jsonb)
                        || COALESCE(EXCLUDED.stats, '{}'::jsonb),
                is_final = live_fight_stats.is_final OR EXCLUDED.is_final,
                updated_at = NOW()
            WHERE NOT live_fight_stats.is_final
               -- Ventana de re-sellado: pasadas RESEAL_AFTER_HOURS desde la
               -- última escritura, la fila sellada vuelve a admitir el total
               -- corregido que ESPN publica en frío.
               OR live_fight_stats.updated_at < NOW() - make_interval(hours => %s)
            """,
            (
                fight_id,
                state,
                status_name,
                status_detail,
                period,
                display_clock,
                json.dumps({**(stats or {}), "pause": pause}, ensure_ascii=False),
                is_final,
                reseal_after_hours,
            ),
        )


def update_live_judges(
    connection: PgConnection, fight_id: int, judges: dict[str, list[int]]
) -> int:
    """Judges' cards, {"<fighter_id>": [29, 28, 28], ...}, into the live row [n-20].

    Apart from the upsert because ESPN publishes and REORDERS them after the row
    is sealed. Both fighters go in one value: ESPN reorders the two lists at
    once, so one old side next to a new one would pair cards that never existed.
    It leaves updated_at alone: that is the clock of the reseal window (and of
    the pruning), and refreshing it here would cancel the cold re-read of the
    figures. Returns the rows changed (0 when the cards are the stored ones)."""
    payload = json.dumps(judges)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE live_fight_stats
            SET stats = COALESCE(stats, '{}'::jsonb)
                        || jsonb_build_object('judges', %s::jsonb)
            WHERE fight_id = %s
              AND (stats -> 'judges') IS DISTINCT FROM %s::jsonb
            """,
            (payload, fight_id, payload),
        )
        return cursor.rowcount


def get_live_clock(
    connection: PgConnection, fight_id: int
) -> tuple[int | None, str | None, bool] | None:
    """(round, clock, paused) of the last live row written for the bout, or None."""
    with connection.cursor() as cursor:
        # ->> turns both a JSON null and a missing key into NULL.
        cursor.execute(
            """
            SELECT period, display_clock, (stats ->> 'pause') IS NOT NULL
            FROM live_fight_stats
            WHERE fight_id = %s
            """,
            (fight_id,),
        )
        row = cursor.fetchone()
    return (row[0], row[1], bool(row[2])) if row else None


def insert_live_fight_stat_sample(connection: PgConnection, fight_id: int) -> int:
    """Timeline del directo (migración 024): copia la fila viva YA FUSIONADA
    como muestra append-only en live_fight_stat_samples.

    Se llama justo después de upsert_live_fight_stats, en la MISMA transacción,
    así que ve el snapshot recién mezclado (aunque el fetch de la pasada fuera
    parcial, la muestra lleva los dos lados). Guardas EN SQL, por construcción:
      - sin stats (NULL o '{}' — el merge del upsert convierte NULL||NULL en
        '{}') o en walkouts (period 0) no hay muestra: la serie empieza con
        el primer asalto;
      - dedup contra la ÚLTIMA muestra de la pelea (state, status_name,
        period, reloj y stats idénticos => 0 filas): el cron de respaldo
        live-results (*/10) solapado con el bucle no duplica, y los descansos
        no acumulan filas congeladas. status_name entra (codex-c1) para que
        la campana (END_OF_ROUND con el reloj y las stats del último
        IN_PROGRESS) quede guardada como muestra propia.
    sampled_at usa clock_timestamp() (hora REAL del insert), no NOW(): NOW()
    es el INICIO de la transacción, y como la transacción por evento abarca
    los GETs a ESPN, un escritor solapado lento (cron */10) estamparía
    timestamps retroactivos y desordenaría la serie para siempre (hallazgo de
    la revisión adversarial 19-jul).
    La serie NO se poda (decisión del dueño 19-jul: la película se conserva);
    una cancelada la borra delete_live_fight_stat_samples y borrar la pelea
    arrastra en cascada. Devuelve las filas insertadas (0 o 1)."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO live_fight_stat_samples
                (fight_id, state, status_name, status_detail, period,
                 display_clock, stats, sampled_at)
            SELECT lfs.fight_id, lfs.state, lfs.status_name, lfs.status_detail,
                   lfs.period, lfs.display_clock, lfs.stats, clock_timestamp()
            FROM (
                -- The series is the film of the FIGURES: cards and pause stay in
                -- the live row, and neither the guards nor the dedup see them.
                SELECT fight_id, state, status_name, status_detail, period,
                       display_clock,
                       stats - ARRAY['judges', 'pause'] AS stats
                FROM live_fight_stats
                WHERE fight_id = %s
            ) lfs
            WHERE lfs.stats IS NOT NULL
              AND lfs.stats <> '{}'::jsonb
              AND COALESCE(lfs.period, 0) >= 1
              AND NOT EXISTS (
                  SELECT 1
                  FROM (
                      SELECT state, status_name, period, display_clock, stats
                      FROM live_fight_stat_samples
                      WHERE fight_id = %s
                      ORDER BY sampled_at DESC, id DESC
                      LIMIT 1
                  ) last
                  WHERE last.state = lfs.state
                    -- The bell (END_OF_ROUND) can repeat the last IN_PROGRESS
                    -- clock and stats: it must still be its own sample.
                    AND last.status_name IS NOT DISTINCT FROM lfs.status_name
                    AND last.period IS NOT DISTINCT FROM lfs.period
                    AND last.display_clock IS NOT DISTINCT FROM lfs.display_clock
                    AND last.stats IS NOT DISTINCT FROM lfs.stats
              )
            """,
            (fight_id, fight_id),
        )
        return cursor.rowcount


def insert_live_fight_stat_sample_at(
    connection: PgConnection,
    fight_id: int,
    state: str,
    status_name: str | None,
    status_detail: str | None,
    period: int | None,
    display_clock: str | None,
    stats: dict[str, dict[str, int]],
    sampled_at,
) -> None:
    """Inserta una muestra con sampled_at EXPLÍCITO (datetime aware).

    Solo para el backfill desde capturas (backfill_live_samples_from_capture):
    la hora de la muestra es la hora REAL de la pasada capturada, no NOW().
    El dedup/guardas los hace el propio backfill en memoria (replay ordenado)."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO live_fight_stat_samples
                (fight_id, state, status_name, status_detail, period,
                 display_clock, stats, sampled_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                fight_id,
                state,
                status_name,
                status_detail,
                period,
                display_clock,
                json.dumps(stats, ensure_ascii=False),
                sampled_at,
            ),
        )


def count_live_fight_stat_samples(connection: PgConnection, fight_id: int) -> int:
    """Muestras existentes de una pelea (guard anti-machaque del backfill:
    no reemplazar una serie en vivo más densa por una captura más pobre)."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM live_fight_stat_samples WHERE fight_id = %s",
            (fight_id,),
        )
        row = cursor.fetchone()
        return int(row[0]) if row else 0


def delete_live_fight_stat_samples(connection: PgConnection, fight_id: int) -> None:
    """Borra la serie de muestras de una pelea (cancelada/aplazada a mitad de
    evento): sin serie, la película no pinta walkouts de algo que no ocurrió."""
    with connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM live_fight_stat_samples WHERE fight_id = %s", (fight_id,)
        )


def last_in_progress_clock(
    connection: PgConnection, fight_id: int, final_round: int | None
) -> str | None:
    """Último reloj visto EN CURSO dentro del asalto final, en formato mm:ss.

    Lo usa `elapsed_end_time` para distinguir la cuenta atrás congelada del
    tiempo transcurrido: una cuenta atrás nunca sube dentro del asalto. Se pide
    solo al escribir el resultado (una vez por pelea), no en cada pasada.
    Devuelve None si aún no hay serie — y entonces NO se escribe hora: sin serie
    es que llegamos tarde, y ahí ESPN ya sirve el transcurrido oficial (medido
    el 16-ago-2026 sobre las 12 finalizaciones del evento 1063). Adivinar salía
    mal en las 12.

    STATUS_END_OF_FIGHT does NOT count, although ESPN sends it with state 'in'
    [n-19]: the fight is over and its clock is as ambiguous as the 'post' one.
    It may repeat the frozen countdown (Steveson 2:26, fight 21249 4:15) or
    already carry the official elapsed time (fight 22271, 12-dic-2026: 3:31 left
    at END_OF_ROUND, then 1:28 at END_OF_FIGHT). In the second case it equalled
    the 'post' clock, read as "frozen", and 1:28 was published as 3:32. When it
    is a countdown, the END_OF_ROUND sample before it holds the same clock, so
    that status must stay.

    Only samples of ``final_round`` count: the clock restarts every round, so the
    last one of the round before says nothing about the finish. If the bout ended
    before any running clock of that round was sampled, the answer is None too
    and ufcstats fills the time, instead of a guess up to 4 minutes off.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT display_clock
            FROM live_fight_stat_samples
            WHERE fight_id = %s
              AND state = 'in'
              AND period = %s
              AND status_name IS DISTINCT FROM 'STATUS_END_OF_FIGHT'
              AND display_clock ~ '^[0-9]+:[0-9]{2}$'
            ORDER BY sampled_at DESC
            LIMIT 1
            """,
            (fight_id, final_round),
        )
        row = cursor.fetchone()
    return row[0] if row else None


def get_final_stats_fight_ids(
    connection: PgConnection,
    fight_ids: list[int],
    reseal_after_hours: int = RESEAL_AFTER_HOURS,
) -> set[int]:
    """Peleas que el bucle NO tiene que volver a pedirle a ESPN en esta pasada.

    Son las que tienen su total SELLADO (is_final) **y el sello todavía
    fresco**. Dos casos quedan fuera a propósito:

    - Una fila 'post' que NO llegó a is_final (el endpoint de stats falló o
      solo respondió un lado en la pasada de cierre): se reintenta barato en
      cada pasada hasta capturar el total completo.
    - Una fila sellada hace más de `reseal_after_hours`: se vuelve a pedir UNA
      vez para recoger las correcciones que ESPN publica en frío. Ver
      RESEAL_AFTER_HOURS, que es donde está medido por qué.
    """
    if not fight_ids:
        return set()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT fight_id
            FROM live_fight_stats
            WHERE fight_id = ANY(%s)
              AND is_final = true
              AND updated_at >= NOW() - make_interval(hours => %s)
            """,
            (fight_ids, reseal_after_hours),
        )
        return {int(row[0]) for row in cursor.fetchall()}


def delete_live_fight_stats(connection: PgConnection, fight_id: int) -> None:
    """Borra la fila viva de una pelea (p. ej. cancelada/aplazada a mitad de
    evento): sin fila, /en-vivo no pinta un 'Final 0/0' de algo que no ocurrió."""
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM live_fight_stats WHERE fight_id = %s", (fight_id,))


def prune_live_fight_stats(connection: PgConnection, older_than_hours: int = 48) -> int:
    """Poda filas viejas: la web solo consulta el evento del día y así la
    tabla se mantiene en ~una cartelera de tamaño."""
    with connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM live_fight_stats WHERE updated_at < NOW() - make_interval(hours => %s)",
            (older_than_hours,),
        )
        return cursor.rowcount
