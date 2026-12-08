# -*- coding: utf-8 -*-
"""Recalcula la prevision PROVISIONAL del modelo en `fight_previews` (migracion 037).

POR QUE EXISTE. La ficha de un combate proximo tiene que ensenar lo que dice el
modelo sin que nadie pulse nada ni llame a Render. Este script calcula, AQUI en
local con predict() anclado al fight_id (lo mismo que `congelar_pronosticos
modelo`), la probabilidad de cada combate proximo y la guarda en fight_previews.
Lo lanza cada manana .github/workflows/refresh-previews.yml (06:00 UTC).

NO ES LA CONGELADA. La congelada (fight_forecasts, migracion 035) es lo que se
dijo ANTES de la velada y la que se mide; MANDA sobre esta. Este script NUNCA
toca fight_forecasts: ni la lee ni la escribe.

QUE COMBATES SON «PROXIMOS»
  * no cancelados (fights.status = 'cancelled' fuera) y sin resultado (ni
    winner_id ni method: un empate o un sin resultado tambien es resultado);
  * de un evento que AUN NO HA EMPEZADO: su inicio es la primera hora conocida
    (early_prelims_time, prelims_time, start_time) o, sin horas, su event_date
    a las 00:00 UTC; y que no tenga NINGUN resultado escrito. Asi el sabado en
    directo no se recalcula nada;
  * que empiecen dentro de los proximos --dias (21 por defecto).
  Un combate que falla se apunta y se sigue con los demas; si fallan TODOS, sale
  con codigo 1 y no escribe nada (algo esta roto: el modelo, la base...).

QUE SE BORRA. Las filas de fight_previews de combates que YA NO son proximos:
cancelados, con resultado o de un evento empezado (o con algun resultado). Los
que estan fuera de la ventana pero siguen siendo proximos se quedan como estan.
Si un combate o un luchador se borra, su fila se va sola (ON DELETE CASCADE).

ESQUINAS. Se calcula con las esquinas de HOY de fights y se guardan las dos.
Quien lea hace lo mismo que con la 035: pareja al reves -> 1 - p_red; otra
pareja -> descartar.

EN SECO POR DEFECTO. Sin --aplicar solo lee (transaccion READ ONLY), calcula y
ensena lo que haria. Con --aplicar escribe con DATABASE_URL:
  * en GitHub Actions es el secreto DATABASE_URL, que tiene permisos de escritura;
  * en local el .env lleva el rol de SOLO LECTURA, asi que a mano se pasa la
    URL del dueno en el entorno, que manda sobre el .env:

      DATABASE_URL=<la del dueno> python -m scripts.calcular_previas --aplicar

  Leer y escribir van en conexiones distintas: calcular tarda minutos y Neon
  mata una sesion que se queda mas de 5 min quieta dentro de una transaccion.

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
    has_preview: bool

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


_HAS_PREVIEW = "EXISTS (SELECT 1 FROM fight_previews p WHERE p.fight_id = f.id)"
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
        has_preview=_HAS_PREVIEW if table_exists else "FALSE",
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
            bool(r[13]),
        )
        for r in rows
    ]


# --------------------------------------------------------------------------- pure helpers
def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def event_start(c: Candidate) -> datetime | None:
    """The first known time of the card; with no times, its date at 00:00 UTC
    (on the Saturday a card with no times counts as started: not touched)."""
    times = [
        _aware(t)
        for t in (c.early_prelims_time, c.prelims_time, c.start_time)
        if t is not None
    ]
    if times:
        return min(times)
    if c.event_date is not None:
        return datetime.combine(c.event_date, time(0), tzinfo=timezone.utc)
    return None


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
        started = start is not None and start <= now
        event_result = any(f.has_result and not f.cancelled for f in event_fights)
        for c in event_fights:
            gone = c.cancelled or c.has_result or started or event_result
            if gone:
                if c.has_preview:
                    stale.append(c.fight_id)
                continue
            if c.red_id is None or c.blue_id is None or c.red_id == c.blue_id:
                # No usable pair: an old preview would be of another pair.
                if c.has_preview:
                    stale.append(c.fight_id)
                continue
            if start is None or start > limit:
                continue
            upcoming.append((start, len(upcoming), c))
    upcoming.sort(key=lambda t: (t[0], t[1]))
    return [c for _s, _i, c in upcoming], sorted(stale)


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
def build_upsert(preview: Preview) -> tuple[str, tuple]:
    updated = [c for c in UPSERT_COLUMNS if c != "fight_id"]
    sql = (
        "INSERT INTO fight_previews (%s) VALUES (%%s, %%s, %%s, %%s, %%s::jsonb, NOW())"
        " ON CONFLICT (fight_id) DO UPDATE SET %s"
        % (
            ", ".join(UPSERT_COLUMNS),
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
    )
    return sql, params


def build_delete(fight_ids: list[int]) -> tuple[str, tuple]:
    return "DELETE FROM fight_previews WHERE fight_id = ANY(%s)", (list(fight_ids),)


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
        help="escribe de verdad con DATABASE_URL (en local, la del dueno en el entorno)",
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
    # The URL is checked BEFORE any connection is opened (or the model loaded).
    dsn = _dsn(owner=False)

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
    if stale:
        print()
        print("YA NO SON PROXIMOS (se borra su previa): %s" % ", ".join(map(str, stale)))

    if upcoming and not previews:
        print()
        print(_summary(0, 0, 0, len(failures)))
        print("ABORTA: han fallado TODOS los combates. No se ha escrito nada.")
        return 1

    if not args.aplicar:
        print()
        print(_summary(len(previews), 0, 0, len(failures)))
        print(
            "SIMULACION. Nada escrito (se escribirian %d y se borrarian %d). "
            "Repite con --aplicar." % (len(previews), len(stale))
        )
        return 0
    if not table:
        print()
        print(
            "ABORTA: falta la tabla fight_previews. Aplica antes db/migrations/037_fight_previews.sql."
        )
        return 1
    if not previews and not stale:
        print()
        print(_summary(0, 0, 0, len(failures)))
        print("Nada que escribir.")
        return 0

    wconn = _connect(dsn, readonly=False)
    try:
        wcur = wconn.cursor()
        for p in previews:
            wcur.execute(*build_upsert(p))
        if stale:
            wcur.execute(*build_delete(stale))
        # 🪤 Explicit commit: psycopg2 does not autocommit (see fijar_videos_evento).
        wconn.commit()
    finally:
        wconn.close()
    print()
    print(_summary(len(previews), len(previews), len(stale), len(failures)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
