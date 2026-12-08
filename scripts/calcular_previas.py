# -*- coding: utf-8 -*-
"""Recalcula la prevision PROVISIONAL del modelo en `fight_previews` (migracion 037).

POR QUE EXISTE. La ficha de un combate proximo tiene que ensenar lo que dice el
modelo sin que nadie pulse nada ni llame a Render. Este script calcula, AQUI en
local con predict() anclado al fight_id (lo mismo que `congelar_pronosticos
modelo`), la probabilidad de cada combate proximo y la guarda en fight_previews.
Lo lanza cada manana .github/workflows/refresh-previews.yml, en cuanto acaba
refresh-upcoming (que corre a las 06:00 UTC y pone las carteleras al dia).

NO ES LA CONGELADA. La congelada (fight_forecasts, migracion 035) es lo que se
dijo ANTES de la velada y la que se mide; MANDA sobre esta. Este script NUNCA
toca fight_forecasts: ni la lee ni la escribe.

QUE COMBATES SON «PROXIMOS»
  * no cancelados (fights.status = 'cancelled' fuera) y sin resultado (ni
    winner_id ni method: un empate o un sin resultado tambien es resultado);
  * de un evento que AUN NO HA EMPEZADO y sin NINGUN resultado escrito. Su
    inicio es la primera hora conocida (early_prelims_time, prelims_time,
    start_time) o, sin horas, su event_date a las 00:00 UTC. 🪤 El scraper
    guarda las horas de seccion con COALESCE(nuevo, viejo): si se aplaza una
    velada se pueden quedar las de la fecha vieja. Por eso una hora de seccion
    solo cuenta si cae en las 8 h antes de start_time (sin start_time, a menos
    de un dia de event_date). Una velada ya empezada no se recalcula; la del
    sabado SI se recalcula esa manana si aun no ha empezado (no pasa nada:
    manda la congelada);
  * que empiecen dentro de los proximos --dias (21 por defecto).
  Un combate que falla se apunta y se sigue con los demas. Si fallan TODOS, sale
  con codigo 1 y no escribe nada (algo esta roto: el modelo, la base...). Si
  fallan DEMASIADOS (mas de uno y mas del 20 %), escribe los buenos y sale con 1
  para que notify-on-failure avise.

QUE SE BORRA. Las filas de fight_previews de combates que YA NO son proximos:
cancelados, con resultado (o de un evento con algun resultado), sin pareja
usable, o de un evento que empezo hace mas de 48 h. NO se borra la de una velada
empezada o en directo sin resultados: no se recalcula, pero se ensena hasta que
llegue su resultado. Tambien se borra la previa de un combate cuyo calculo falla
hoy y que tiene mas de 48 h: no se ensena una prevision vieja sin limite. Los que
estan fuera de la ventana pero siguen siendo proximos se quedan como estan. Si
un combate o un luchador se borra, su fila se va sola (ON DELETE CASCADE).

ESQUINAS. Se calcula con las esquinas de HOY de fights y se guardan las dos.
Quien lea hace lo mismo que con la 035: pareja al reves -> 1 - p_red; otra
pareja -> descartar.

EN SECO POR DEFECTO. Sin --aplicar solo lee (transaccion READ ONLY, con
DATABASE_URL), calcula y ensena lo que haria. Con --aplicar escribe con
DATABASE_URL_OWNER, como congelar_pronosticos y fijar_videos_evento:
  * en local ya esta en el .env (DATABASE_URL es el rol de solo lectura);
  * en GitHub Actions el workflow la pasa con el secreto DATABASE_URL.
  Sin DATABASE_URL_OWNER aborta ANTES de conectar o cargar el modelo; nunca cae
  a la de lectura. No metas la del dueno en DATABASE_URL: en PowerShell
  `$env:DATABASE_URL` se queda en la consola y el siguiente pytest iria contra
  PRODUCCION con permisos de escritura.
  Leer y escribir van en conexiones distintas: calcular tarda minutos y Neon
  mata una sesion que se queda mas de 5 min quieta dentro de una transaccion.
  Cada UPSERT vuelve a mirar fights: solo escribe si la pareja sigue igual, no
  cancelada, sin resultado y sin NINGUN resultado en su evento (lo que cambie
  mientras se calcula no se pisa). El DELETE igual: solo borra la fila con el
  computed_at leido y si el motivo sigue valiendo AHORA, comprobado en SQL; el
  resumen cuenta lo que devuelve RETURNING y nombra lo que no se borro.
  Con --aplicar, DATABASE_URL y DATABASE_URL_OWNER tienen que ser la MISMA base
  (mismo host, con o sin -pooler, y mismo nombre); si no, sale con 1 antes de
  abrir nada.

USO
  python -m scripts.calcular_previas                 # en seco, ventana de 21 dias
  python -m scripts.calcular_previas --dias 35       # otra ventana
  python -m scripts.calcular_previas --aplicar       # escribe (ver arriba)
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Iterable

from scripts import congelar_pronosticos as cp

# Reused from the freezing script, NOT copied: the same DSN rules, the same
# read-only connection and the same in-process predict(). Module attributes so
# the tests can swap them.
_dsn = cp._dsn
_connect = cp._connect
_local_predictor = cp._local_predictor

DEFAULT_DAYS = 21
# A section time counts only if it falls this long before start_time (or, with
# no start_time, this close to event_date): older ones are from a postponement.
SECTION_WINDOW = timedelta(hours=8)
DATE_TOLERANCE = timedelta(days=1)
# A started card with no result yet keeps its previews this long after its start.
STARTED_GRACE = timedelta(hours=48)
# A preview whose fight fails today is deleted once it is older than this.
FAILED_PREVIEW_MAX_AGE = timedelta(hours=48)
# Partial failure turns the run red above this share (and above one fight).
FAILURE_SHARE = 0.2

# Order of the UPSERT; the test checks every one exists in migration 037.
UPSERT_COLUMNS = (
    "fight_id",
    "red_fighter_id",
    "blue_fighter_id",
    "p_red",
    "detail",
    "computed_at",
)


# --------------------------------------------------------------------------- data
@dataclass(frozen=True)
class Candidate:
    fight_id: int
    event_id: int
    red_id: int | None
    blue_id: int | None
    red_name: str | None
    blue_name: str | None
    status: str | None
    winner_id: int | None
    method: str | None
    event_date: date | None
    start_time: datetime | None
    prelims_time: datetime | None
    early_prelims_time: datetime | None
    preview_computed_at: datetime | None

    @property
    def has_preview(self) -> bool:
        return self.preview_computed_at is not None

    @property
    def cancelled(self) -> bool:
        return self.status == "cancelled"

    @property
    def has_result(self) -> bool:
        return bool(self.winner_id or self.method)


@dataclass(frozen=True)
class Preview:
    fight_id: int
    red_fighter_id: int
    blue_fighter_id: int
    p_red: float
    detail: dict[str, Any]


_HAS_PREVIEW = "(SELECT p.computed_at FROM fight_previews p WHERE p.fight_id = f.id)"
_EVENTS_WITH_PREVIEW = (
    " OR e.id IN (SELECT f2.event_id FROM fight_previews p2"
    " JOIN fights f2 ON f2.id = p2.fight_id)"
)

# ALL the fights (cancelled ones too) of the events in the date window and of
# the events that already have a preview: the event-level checks («has it
# started?», «does it have any result?») need the whole card.
CANDIDATES_SQL = """
    SELECT f.id, f.event_id, f.fighter_red_id, f.fighter_blue_id,
           COALESCE(r.name, f.fighter_red_name), COALESCE(b.name, f.fighter_blue_name),
           f.status, f.winner_id, f.method,
           e.event_date, e.start_time, e.prelims_time, e.early_prelims_time,
           {has_preview}
    FROM fights f
    JOIN events e ON e.id = f.event_id
    LEFT JOIN fighters r ON r.id = f.fighter_red_id
    LEFT JOIN fighters b ON b.id = f.fighter_blue_id
    WHERE COALESCE(e.event_date, e.start_time::date) BETWEEN %s AND %s{with_preview}
    ORDER BY e.event_date NULLS LAST, f.event_id, f.bout_order NULLS LAST, f.id
"""


def candidates_sql(table_exists: bool) -> str:
    """Without migration 037 the query must not name fight_previews."""
    return CANDIDATES_SQL.format(
        has_preview=_HAS_PREVIEW if table_exists else "NULL::timestamptz",
        with_preview=_EVENTS_WITH_PREVIEW if table_exists else "",
    )


def date_range(now: datetime, days: int) -> tuple[date, date]:
    """The event_date range to read, padded on both sides: event_date is the
    local date of the event and the start may fall on the next UTC day."""
    today = now.astimezone(timezone.utc).date()
    return today - timedelta(days=2), today + timedelta(days=days + 2)


def candidates_from_rows(rows: Iterable[tuple]) -> list[Candidate]:
    return [
        Candidate(
            int(r[0]),
            int(r[1]),
            r[2],
            r[3],
            r[4],
            r[5],
            r[6],
            r[7],
            r[8],
            r[9],
            r[10],
            r[11],
            r[12],
            _aware(r[13]) if isinstance(r[13], datetime) else None,
        )
        for r in rows
    ]


# --------------------------------------------------------------------------- pure helpers
def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _date_start(c: Candidate) -> datetime | None:
    if c.event_date is None:
        return None
    return datetime.combine(c.event_date, time(0), tzinfo=timezone.utc)


def event_start(c: Candidate) -> datetime | None:
    """The first CONSISTENT known time of the card; with no times, its date at
    00:00 UTC (on the Saturday a card with no times is not recomputed).

    🪤 The scraper keeps section times with COALESCE(new, old) while event_date
    and start_time are overwritten: after a postponement the old section times
    stay. A section time only counts if it falls within SECTION_WINDOW before
    start_time or, with no start_time, within DATE_TOLERANCE of event_date."""
    sections = [_aware(t) for t in (c.early_prelims_time, c.prelims_time) if t is not None]
    if c.start_time is not None:
        main = _aware(c.start_time)
        return min([main] + [t for t in sections if main - SECTION_WINDOW <= t <= main])
    day = _date_start(c)
    if day is not None:
        sections = [
            t
            for t in sections
            if day - DATE_TOLERANCE <= t < day + timedelta(days=1) + DATE_TOLERANCE
        ]
    if sections:
        return min(sections)
    return day


def plan_previews(
    candidates: list[Candidate], now: datetime, days: int
) -> tuple[list[Candidate], list[int]]:
    """(the fights to compute, sorted by start; the fight ids whose preview
    must be deleted because they are not upcoming any more)."""
    now = _aware(now)
    limit = now + timedelta(days=days)
    by_event: dict[int, list[Candidate]] = {}
    for c in candidates:
        by_event.setdefault(c.event_id, []).append(c)

    upcoming: list[tuple[datetime, int, Candidate]] = []
    stale: list[int] = []
    for event_fights in by_event.values():
        start = event_start(event_fights[0])
        # Started: not recomputed. But its previews are NOT deleted for that
        # alone (a live card, or a date-only card on its Saturday morning,
        # still shows them): only once its result arrives or long after.
        started = start is not None and start <= now
        long_started = start is not None and start + STARTED_GRACE <= now
        event_result = any(f.has_result and not f.cancelled for f in event_fights)
        for c in event_fights:
            gone = c.cancelled or c.has_result or event_result or long_started
            if gone:
                if c.has_preview:
                    stale.append(c.fight_id)
                continue
            if c.red_id is None or c.blue_id is None or c.red_id == c.blue_id:
                # No usable pair: an old preview would be of another pair.
                if c.has_preview:
                    stale.append(c.fight_id)
                continue
            if started or start is None or start > limit:
                continue
            upcoming.append((start, len(upcoming), c))
    upcoming.sort(key=lambda t: (t[0], t[1]))
    return [c for _s, _i, c in upcoming], sorted(stale)


def too_many_failures(failed: int, total: int) -> bool:
    """A partial failure turns the run RED when it is systematic: more than one
    fight and more than FAILURE_SHARE of them."""
    return failed > 1 and failed > FAILURE_SHARE * total


def old_failed_previews(
    upcoming: list[Candidate], previews: list["Preview"], now: datetime
) -> list[int]:
    """Fights that failed today and whose stored preview is too old to show."""
    ok = {p.fight_id for p in previews}
    limit = _aware(now) - FAILED_PREVIEW_MAX_AGE
    return [
        c.fight_id
        for c in upcoming
        if c.fight_id not in ok
        and c.preview_computed_at is not None
        and c.preview_computed_at <= limit
    ]


def _valid_probability(value: Any) -> float | None:
    try:
        p = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(p) or not 0 <= p <= 1:
        return None
    return p


def compute_previews(
    upcoming: list[Candidate],
    predictor: Callable[[int, int, int], dict],
    trained_at: str | None,
) -> tuple[list[Preview], list[str]]:
    """predict() for each fight with TODAY's corners. A failure is recorded and
    the loop goes on with the rest."""
    previews: list[Preview] = []
    failures: list[str] = []
    for c in upcoming:
        try:
            result = predictor(c.red_id, c.blue_id, c.fight_id)
            p = _valid_probability(result.get("redProbability"))
            if p is None:
                raise ValueError(
                    "probabilidad imposible: %r" % (result.get("redProbability"),)
                )
        except Exception as exc:  # noqa: BLE001 - one fight must not stop the rest
            failures.append("%s: %s: %s" % (c.fight_id, type(exc).__name__, exc))
            continue
        detail = cp._model_detail(result)
        detail["modelTrainedAt"] = result.get("modelTrainedAt") or trained_at
        previews.append(Preview(c.fight_id, c.red_id, c.blue_id, p, detail))
    return previews, failures


# --------------------------------------------------------------------------- SQL
# «Its event already has a result»: the same definition as plan_previews (a
# draw or a no contest counts: method set, winner NULL; a cancelled fight's
# result does not). Alias r over fights, correlated with f.
_EVENT_HAS_RESULT = (
    "EXISTS (SELECT 1 FROM fights r WHERE r.event_id = f.event_id"
    " AND r.status IS DISTINCT FROM 'cancelled'"
    " AND (r.winner_id IS NOT NULL OR r.method IS NOT NULL))"
)


def build_upsert(preview: Preview) -> tuple[str, tuple]:
    """UPSERT by fight_id, but ONLY if fights still has the same pair, not
    cancelled, with no result and with no result in ITS EVENT either:
    computing takes minutes and refresh-upcoming (or a live card) may have
    changed things meanwhile. RETURNING tells what was written."""
    updated = [c for c in UPSERT_COLUMNS if c != "fight_id"]
    sql = (
        "INSERT INTO fight_previews (%s)"
        " SELECT %%s, %%s, %%s, %%s, %%s::jsonb, NOW()"
        " WHERE EXISTS (SELECT 1 FROM fights f WHERE f.id = %%s"
        " AND f.fighter_red_id = %%s AND f.fighter_blue_id = %%s"
        " AND f.status IS DISTINCT FROM 'cancelled'"
        " AND f.winner_id IS NULL AND f.method IS NULL"
        " AND NOT %s)"
        " ON CONFLICT (fight_id) DO UPDATE SET %s"
        " RETURNING fight_id"
        % (
            ", ".join(UPSERT_COLUMNS),
            _EVENT_HAS_RESULT,
            ", ".join("%s = EXCLUDED.%s" % (c, c) for c in updated),
        )
    )
    params = (
        preview.fight_id,
        preview.red_fighter_id,
        preview.blue_fighter_id,
        preview.p_red,
        json.dumps(
            preview.detail, ensure_ascii=False, default=cp._json_default, sort_keys=True
        ),
        preview.fight_id,
        preview.red_fighter_id,
        preview.blue_fighter_id,
    )
    return sql, params


@dataclass(frozen=True)
class StaleRow:
    """A preview to delete: the computed_at READ (the DELETE only takes that
    very row) and whether it is there because its fight failed today."""

    fight_id: int
    computed_at: datetime
    old_failed: bool = False


def _interval(delta: timedelta) -> str:
    return "INTERVAL '%d hours'" % (delta // timedelta(hours=1))


def _event_start_sql() -> str:
    """event_start() in SQL: the first CONSISTENT known time of the card; with
    no times, event_date at 00:00 UTC. LEAST ignores NULLs."""
    main = "e.start_time"
    day = "(e.event_date::timestamp AT TIME ZONE 'UTC')"

    def near_main(col: str) -> str:
        return "CASE WHEN %s BETWEEN %s - %s AND %s THEN %s END" % (
            col,
            main,
            _interval(SECTION_WINDOW),
            main,
            col,
        )

    def near_day(col: str) -> str:
        # Without event_date Python keeps every section time.
        return "CASE WHEN %s IS NULL OR (%s >= %s - %s AND %s < %s + %s) THEN %s END" % (
            day,
            col,
            day,
            _interval(DATE_TOLERANCE),
            col,
            day,
            _interval(timedelta(days=1) + DATE_TOLERANCE),
            col,
        )

    sections = ("e.early_prelims_time", "e.prelims_time")
    return (
        "(CASE WHEN %s IS NOT NULL THEN LEAST(%s, %s)"
        " ELSE COALESCE(LEAST(%s), %s) END)"
        % (
            main,
            main,
            ", ".join(near_main(c) for c in sections),
            ", ".join(near_day(c) for c in sections),
            day,
        )
    )


def build_delete(stale: list[StaleRow], now: datetime) -> tuple[str, tuple]:
    """DELETE the previews decided at reading, but ONLY if (a) the row is
    still the one read (same computed_at: a newer preview survives) and (b)
    the reason still holds NOW, rechecked in SQL with the rules of
    plan_previews (a fight re-activated meanwhile keeps its preview).
    RETURNING tells what was really deleted."""
    now = _aware(now)
    sql = (
        "DELETE FROM fight_previews p"
        " USING unnest(%%s::bigint[], %%s::timestamptz[], %%s::boolean[])"
        " AS v(fight_id, computed_at, old_failed),"
        " fights f JOIN events e ON e.id = f.event_id"
        " WHERE f.id = p.fight_id"
        " AND p.fight_id = v.fight_id AND p.computed_at = v.computed_at AND ("
        "(v.old_failed AND p.computed_at <= %%s)"
        " OR f.status = 'cancelled'"
        " OR f.winner_id IS NOT NULL OR f.method IS NOT NULL"
        " OR %s"
        " OR f.fighter_red_id IS NULL OR f.fighter_blue_id IS NULL"
        " OR f.fighter_red_id = f.fighter_blue_id"
        " OR %s <= %%s)"
        " RETURNING p.fight_id" % (_EVENT_HAS_RESULT, _event_start_sql())
    )
    params = (
        [s.fight_id for s in stale],
        [s.computed_at for s in stale],
        [s.old_failed for s in stale],
        now - FAILED_PREVIEW_MAX_AGE,
        now - STARTED_GRACE,
    )
    return sql, params


def _host_key(host: str | None) -> str | None:
    """Neon's pooled host is the direct one with «-pooler» in its first label."""
    if not host:
        return host
    first, dot, rest = host.lower().partition(".")
    if first.endswith("-pooler"):
        first = first[: -len("-pooler")]
    return first + dot + rest


def same_database(read_dsn: str, write_dsn: str) -> str | None:
    """None if both URLs point at the same host (pooled or not) and dbname;
    otherwise why not (with no user or password in it)."""
    from psycopg2.extensions import parse_dsn  # inside: no DB driver at import

    try:
        read, write = parse_dsn(read_dsn), parse_dsn(write_dsn)
    except Exception:  # noqa: BLE001 - the DSN text may hold a password
        return "no se puede leer una de las dos URLs"
    if _host_key(read.get("host")) != _host_key(write.get("host")):
        return "host distinto: %s / %s" % (read.get("host"), write.get("host"))
    if read.get("dbname") != write.get("dbname"):
        return "base distinta: %s / %s" % (read.get("dbname"), write.get("dbname"))
    return None


def _table_exists(cur) -> bool:
    cur.execute("SELECT to_regclass('public.fight_previews')")
    row = cur.fetchone()
    return bool(row and row[0])


# --------------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="calcular_previas",
        description="Recalcula la prevision provisional del modelo (fight_previews). En seco salvo --aplicar.",
    )
    parser.add_argument(
        "--dias",
        type=int,
        default=DEFAULT_DAYS,
        help="ventana: combates de eventos que empiezan en los proximos N dias (%d)"
        % DEFAULT_DAYS,
    )
    parser.add_argument(
        "--aplicar",
        action="store_true",
        help="escribe de verdad con DATABASE_URL_OWNER (entorno o .env)",
    )
    return parser


def _summary(computed: int, written: int, deleted: int, failed: int) -> str:
    return "RESUMEN: %d calculados · %d escritos · %d borrados · %d fallos" % (
        computed,
        written,
        deleted,
        failed,
    )


def main(argv=None, now: datetime | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.dias < 0:
        raise SystemExit("--dias no puede ser negativo.")
    now = now or datetime.now(timezone.utc)
    # Both URLs are checked BEFORE any connection is opened (or the model
    # loaded). Writing NEVER falls back to the read-only URL.
    dsn = _dsn(owner=False)
    write_dsn = _dsn(owner=True) if args.aplicar else None
    if write_dsn is not None:
        # Read in one base and write in another would delete/write by ids
        # taken from the wrong database. Checked before anything is opened.
        why = same_database(dsn, write_dsn)
        if why:
            print(
                "ABORTA: DATABASE_URL (lectura) y DATABASE_URL_OWNER (escritura) no "
                "apuntan a la misma base (%s). No se ha abierto nada ni escrito nada." % why
            )
            return 1

    conn = _connect(dsn, readonly=True)
    try:
        cur = conn.cursor()
        table = _table_exists(cur)
        cur.execute(candidates_sql(table), date_range(now, args.dias))
        candidates = candidates_from_rows(cur.fetchall())
    finally:
        conn.close()

    upcoming, stale = plan_previews(candidates, now, args.dias)
    names = {c.fight_id: "%s vs %s" % (c.red_name, c.blue_name) for c in candidates}
    print(
        "PREVIAS · %s · ventana de %d dias · %d combates proximos · %d filas que ya no lo son"
        % (now.strftime("%Y-%m-%d %H:%M UTC"), args.dias, len(upcoming), len(stale))
    )
    if not table:
        print("  (la tabla fight_previews aun no existe: migracion 037 sin aplicar)")
        if args.aplicar:
            # Before loading the model: nothing could be written anyway.
            print()
            print(
                "ABORTA: falta la tabla fight_previews. Aplica antes db/migrations/037_fight_previews.sql."
            )
            return 1

    previews: list[Preview] = []
    failures: list[str] = []
    if upcoming:
        predictor, trained_at = _local_predictor()
        previews, failures = compute_previews(upcoming, predictor, trained_at)

    print()
    print("PREVISIONES (p del rojo)")
    for p in previews:
        print(
            "  %6d %.4f %-7s %s"
            % (p.fight_id, p.p_red, cp.level(p.p_red), names.get(p.fight_id, ""))
        )
    for f in failures:
        print("  FALLO %s" % f)
    all_failed = bool(upcoming) and not previews
    old_failed = old_failed_previews(upcoming, previews, now)
    hours = FAILED_PREVIEW_MAX_AGE // timedelta(hours=1)
    if old_failed and all_failed:
        # Nothing is written when everything fails, deletions included.
        print(
            "  (previa de mas de %d h de un combate que falla: se queda, porque se aborta "
            "sin escribir; la web ya ignora las de mas de 36 h) %s"
            % (hours, ", ".join(map(str, old_failed)))
        )
    elif old_failed:
        print(
            "  (previa de mas de %d h de un combate que falla: se borra) %s"
            % (hours, ", ".join(map(str, old_failed)))
        )
    red = too_many_failures(len(failures), len(upcoming))
    if stale:
        print()
        print(
            "YA NO SON PROXIMOS (%s): %s"
            % (
                "su previa se queda: se aborta sin escribir" if all_failed else "se borra su previa",
                ", ".join(map(str, stale)),
            )
        )
    preview_at = {c.fight_id: c.preview_computed_at for c in candidates}
    failed_ids = set(old_failed)
    targets = [
        StaleRow(i, preview_at[i], i in failed_ids)
        for i in sorted(set(stale) | failed_ids)
        if preview_at.get(i) is not None
    ]

    if all_failed:
        print()
        print(_summary(0, 0, 0, len(failures)))
        print("ABORTA: han fallado TODOS los combates. No se ha escrito nada.")
        return 1

    if not args.aplicar:
        print()
        print(_summary(len(previews), 0, 0, len(failures)))
        print(
            "SIMULACION. Nada escrito (se escribirian %d y se borrarian %d). "
            "Repite con --aplicar." % (len(previews), len(targets))
        )
        return _failure_exit(red, len(failures), len(upcoming))
    if not previews and not targets:
        print()
        print(_summary(0, 0, 0, len(failures)))
        print("Nada que escribir.")
        return 0

    written: list[int] = []
    skipped: list[int] = []
    deleted: set[int] = set()
    wconn = _connect(write_dsn, readonly=False)
    try:
        wcur = wconn.cursor()
        for p in previews:
            wcur.execute(*build_upsert(p))
            (written if wcur.fetchone() else skipped).append(p.fight_id)
        if targets:
            wcur.execute(*build_delete(targets, now))
            deleted = {int(r[0]) for r in wcur.fetchall()}
        # 🪤 Explicit commit: psycopg2 does not autocommit (see fijar_videos_evento).
        wconn.commit()
    finally:
        wconn.close()
    kept = [t.fight_id for t in targets if t.fight_id not in deleted]
    print()
    if skipped:
        print(
            "CAMBIARON mientras se calculaba (pareja, cancelado o resultado), no se escriben: %s"
            % ", ".join(map(str, skipped))
        )
    if kept:
        print(
            "CAMBIARON antes de borrar (el motivo ya no vale o hay una previa nueva), "
            "no se borran: %s" % ", ".join(map(str, kept))
        )
    print(_summary(len(previews), len(written), len(deleted), len(failures)))
    return _failure_exit(red, len(failures), len(upcoming))


def _failure_exit(red: bool, failed: int, total: int) -> int:
    if not red:
        return 0
    print(
        "DEMASIADOS FALLOS: %d de %d combates. Lo bueno se ha calculado; sale en ROJO."
        % (failed, total)
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
