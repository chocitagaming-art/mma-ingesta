# -*- coding: utf-8 -*-
"""Congela SOLO los pronosticos de la velada de esta semana (sola-7).

POR QUE EXISTE. Congelar dependia de que alguien abriera una sesion el viernes:
la velada que se olvida se pierde para medir al modelo, y no se puede rehacer.
Este script lo lanza .github/workflows/freeze-forecasts.yml, a la hora que manda
el despertador (Cloudflare):

  viernes 20:00Z  tras el pesaje, con las cuotas refrescadas a las 19:00Z
  sabado  10:00Z  segunda pasada, solo para lo que falte (cuotas a las 09:00Z)

Encuentra la velada por si mismo (las que empiezan en las proximas 48 h; si no
hay, sale en verde sin hacer nada) y guarda en fight_forecasts el modelo
(`model`) y las cuotas sin margen (`casas`), con las mismas funciones que
scripts/congelar_pronosticos.py. Ese script sigue siendo la reserva manual.

REGLAS
  * INMUTABLE. ON CONFLICT DO NOTHING y sin opcion de reemplazar: lo congelado,
    incluido lo que se congelo a mano, no se toca ni se vuelve a calcular.
  * NUNCA una velada empezada: ni con algun resultado, ni pasada su primera hora
    conocida (event_start, la misma regla que las previas). Se comprueba al leer
    y OTRA VEZ en el INSERT, porque calcular tarda.
  * Un combate que no se puede congelar (rival sin confirmar, sin cuota) no frena
    a los demas.
  * ROJO (y notify-on-failure abre su Issue) si falla el modelo en algun combate,
    si lo congelado es de OTRA pareja, o si falta algo y ya no queda otra pasada
    antes de que empiece. El viernes, lo que falta solo se apunta.

USO
  python -m scripts.congelar_velada              # en seco
  python -m scripts.congelar_velada --aplicar    # escribe con DATABASE_URL_OWNER
  python -m scripts.congelar_velada --horas 600  # ensayo con una velada lejana
                                                 # (con --aplicar, 48 como maximo)
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from scripts import calcular_previas as cprev
from scripts import congelar_pronosticos as cp

# Module attributes so the tests can swap them.
_dsn = cp._dsn
_connect = cp._connect
_table_exists = cp._table_exists
_existing = cp._existing
_local_predictor = cp._local_predictor

DEFAULT_HOURS = 48
# The despertador's slots, (weekday, hour UTC). tests/test_congelar_velada.py
# ties them to despertador/worker.js.
PASSES = ((4, 20), (5, 10))
SOURCES = ("model", "casas")

# LEFT JOIN: an event with an empty card must be noticed, not skipped.
CARDS_SQL = """
    SELECT e.id, e.name, e.event_date, e.start_time, e.prelims_time, e.early_prelims_time,
           f.id, f.fighter_red_id, f.fighter_blue_id,
           COALESCE(r.name, f.fighter_red_name), COALESCE(b.name, f.fighter_blue_name),
           f.status, f.winner_id, f.method, f.odds_red, f.odds_blue
    FROM events e
    LEFT JOIN fights f ON f.event_id = e.id
    LEFT JOIN fighters r ON r.id = f.fighter_red_id
    LEFT JOIN fighters b ON b.id = f.fighter_blue_id
    WHERE COALESCE(e.event_date, e.start_time::date) BETWEEN %s AND %s
    ORDER BY e.event_date NULLS LAST, e.id, f.bout_order NULLS LAST, f.id
"""


# --------------------------------------------------------------------------- data
@dataclass
class Card:
    event_id: int
    name: str
    start: datetime | None
    fights: dict[int, cp.DbFight] = field(default_factory=dict)

    @property
    def alive(self) -> list[cp.DbFight]:
        return [f for f in self.fights.values() if f.status != "cancelled"]

    @property
    def has_result(self) -> bool:
        return any(f.winner_id or f.method for f in self.alive)


@dataclass
class Plan:
    """What one card needs: rows to insert, what is missing (tolerated while
    another pass is left) and what is broken (always red)."""

    to_write: list[cp.Forecast] = field(default_factory=list)
    already: int = 0
    missing: list[str] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)


def _start(event_date, start_time, prelims_time, early_prelims_time) -> datetime | None:
    """event_start() of the previews, fed with an event's times alone."""
    return cprev.event_start(
        cprev.Candidate(
            fight_id=0,
            event_id=0,
            red_id=None,
            blue_id=None,
            red_name=None,
            blue_name=None,
            status=None,
            winner_id=None,
            method=None,
            event_date=event_date,
            start_time=start_time,
            prelims_time=prelims_time,
            early_prelims_time=early_prelims_time,
            preview_computed_at=None,
        )
    )


def cards_from_rows(rows: Iterable[tuple]) -> list[Card]:
    cards: dict[int, Card] = {}
    for r in rows:
        event_id = int(r[0])
        if event_id not in cards:
            cards[event_id] = Card(event_id, r[1] or "", _start(*r[2:6]))
        if r[6] is None:
            continue
        cards[event_id].fights[int(r[6])] = cp.DbFight(
            int(r[6]),
            event_id,
            r[7],
            r[8],
            r[9] or "?",
            r[10] or "?",
            r[11],
            r[12],
            r[13],
            cp._num(r[14]),
            cp._num(r[15]),
        )
    return list(cards.values())


# --------------------------------------------------------------------------- pure helpers
def upcoming_cards(cards: list[Card], now: datetime, hours: int) -> list[Card]:
    """Cards that have NOT started and start within `hours`. A card whose
    fights are all cancelled is not one; an empty card is (it is a problem)."""
    return [
        c
        for c in cards
        if c.start is not None
        and now < c.start <= now + timedelta(hours=hours)
        and not c.has_result
        and (c.alive or not c.fights)
    ]


def next_pass(now: datetime) -> datetime:
    """The next automatic pass strictly after `now` (UTC)."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    days = [midnight + timedelta(days=d) for d in range(8)]
    slots = [
        day + timedelta(hours=hour)
        for day in days
        for weekday, hour in PASSES
        if day.weekday() == weekday
    ]
    return min(s for s in slots if s > now)


def is_last_chance(card: Card, now: datetime) -> bool:
    return card.start is not None and card.start <= next_pass(now)


def _label(f: cp.DbFight, source: str) -> str:
    return "%s %s (%s vs %s)" % (
        f.id,
        cp.SOURCE_LABEL[source],
        f.red_name,
        f.blue_name,
    )


def plan_card(
    card: Card,
    existing: dict[tuple[int, str], tuple],
    get_predictor: Callable[[], tuple[Callable[[int, int, int], dict], str | None]],
    origin: str,
) -> Plan:
    plan = Plan()
    if not card.fights:
        plan.missing.append("la cartelera esta vacia")
    for f in card.alive:
        for source in SOURCES:
            label = _label(f, source)
            old = existing.get((f.id, source))
            if old is not None:
                if {old[0], old[1]} == {f.red_id, f.blue_id}:
                    plan.already += 1
                else:
                    plan.broken.append("%s: lo congelado es de OTRA pareja" % label)
                continue
            if f.red_id is None or f.blue_id is None or f.red_id == f.blue_id:
                plan.missing.append("%s: rival sin confirmar" % label)
                continue
            if source == "casas":
                # freeze_casas returns nothing for a fight without usable odds.
                rows = cp.freeze_casas({f.id: f}, origin)
                if not rows:
                    plan.missing.append("%s: sin cuota en la base" % label)
                plan.to_write.extend(rows)
                continue
            try:
                predictor, trained_at = get_predictor()
                row = cp.freeze_model({f.id: f}, predictor, trained_at, origin)[0]
                if cprev._valid_probability(row.p_red) is None:
                    raise ValueError("probabilidad imposible: %r" % row.p_red)
            except Exception as exc:  # noqa: BLE001 - one fight must not stop the rest
                plan.broken.append("%s: %s: %s" % (label, type(exc).__name__, exc))
                continue
            plan.to_write.append(row)
    return plan


# --------------------------------------------------------------------------- SQL
def build_guarded_insert(fc: cp.Forecast) -> tuple[str, tuple]:
    """INSERT only if NOW the fight still has the same pair and is alive, and
    its card has neither a result nor started. Never overwrites. RETURNING
    tells whether it was written."""
    plain, values = cp.build_insert(fc, replace=False)
    placeholders = plain[plain.index("VALUES (") + len("VALUES (") : plain.rindex(") ON CONFLICT")]
    sql = (
        "INSERT INTO fight_forecasts (%s) SELECT %s"
        " WHERE EXISTS (SELECT 1 FROM fights f JOIN events e ON e.id = f.event_id"
        " WHERE f.id = %%s AND f.fighter_red_id = %%s AND f.fighter_blue_id = %%s"
        " AND f.status IS DISTINCT FROM 'cancelled'"
        " AND NOT %s AND %s > NOW())"
        " ON CONFLICT (fight_id, source) DO NOTHING RETURNING fight_id"
        % (
            ", ".join(cp.INSERT_COLUMNS),
            placeholders,
            cprev._EVENT_HAS_RESULT,
            cprev._event_start_sql(),
        )
    )
    return sql, values + (fc.fight_id, fc.red_fighter_id, fc.blue_fighter_id)


def write(dsn: str, forecasts: list[cp.Forecast]) -> tuple[int, list[cp.Forecast]]:
    """(rows written, the ones the guard or a conflict left out)."""
    conn = _connect(dsn, readonly=False)
    lost: list[cp.Forecast] = []
    try:
        cur = conn.cursor()
        for fc in forecasts:
            cur.execute(*build_guarded_insert(fc))
            if cur.fetchone() is None:
                lost.append(fc)
        # 🪤 Explicit commit: psycopg2 does not autocommit (see fijar_videos_evento).
        conn.commit()
    finally:
        conn.close()
    return len(forecasts) - len(lost), lost


# --------------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="congelar_velada",
        description="Congela el modelo y las casas de la velada de esta semana. En seco salvo --aplicar.",
    )
    parser.add_argument(
        "--horas",
        type=int,
        default=DEFAULT_HOURS,
        help="velada que empieza en las proximas N horas (%d)" % DEFAULT_HOURS,
    )
    parser.add_argument(
        "--aplicar",
        action="store_true",
        help="escribe de verdad con DATABASE_URL_OWNER (entorno o .env)",
    )
    return parser


def main(argv=None, now: datetime | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.aplicar and args.horas > DEFAULT_HOURS:
        # A forecast frozen weeks ahead could never be corrected.
        raise SystemExit("Con --aplicar, --horas no puede pasar de %d." % DEFAULT_HOURS)
    now = cprev._aware(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    # Both URLs are checked before any connection is opened.
    dsn = _dsn(owner=False)
    write_dsn = _dsn(owner=True) if args.aplicar else None
    if write_dsn is not None:
        why = cprev.same_database(dsn, write_dsn)
        if why:
            print("ABORTA: las dos URLs no apuntan a la misma base (%s)." % why)
            return 1

    conn = _connect(dsn, readonly=True)
    try:
        cur = conn.cursor()
        if not _table_exists(cur):
            print("ABORTA: falta la tabla fight_forecasts (migracion 035).")
            return 1
        cur.execute(CARDS_SQL, cprev.date_range(now, args.horas // 24 + 1))
        cards = upcoming_cards(cards_from_rows(cur.fetchall()), now, args.horas)
        existing = _existing(cur, sorted(i for c in cards for i in c.fights))
    finally:
        conn.close()

    print(
        "CONGELAR · %s · proximas %d h"
        % (now.strftime("%Y-%m-%d %H:%M UTC"), args.horas)
    )
    if not cards:
        print("No hay velada por empezar. Nada que hacer.")
        return 0

    loaded: list[Any] = []

    def get_predictor():
        # Loading takes a minute: once, and only if some fight needs it. A load
        # that fails is not retried fight by fight.
        if not loaded:
            try:
                loaded.append(_local_predictor())
            except Exception as exc:  # noqa: BLE001 - the odds are still frozen
                loaded.append(exc)
        if isinstance(loaded[0], Exception):
            raise loaded[0]
        return loaded[0]

    origin = "sabado" if now.weekday() == 5 else "viernes"
    red = False
    for card in cards:
        plan = plan_card(card, existing, get_predictor, origin)
        print()
        print(
            "VELADA %s · %s · empieza %s · %d combates vivos"
            % (
                card.event_id,
                card.name,
                card.start.strftime("%Y-%m-%d %H:%M UTC"),
                len(card.alive),
            )
        )
        cp._print_plan(plan.to_write, card.fights)
        done = len(plan.to_write)
        if args.aplicar and plan.to_write:
            done, lost = write(write_dsn, plan.to_write)
            plan.missing += [
                "%s: cambio mientras se calculaba, no se escribe"
                % _label(card.fights[fc.fight_id], fc.source)
                for fc in lost
            ]
        for line in plan.broken:
            print("  FALLO %s" % line)
        for line in plan.missing:
            print("  falta %s" % line)
        print(
            "RESUMEN: %d %s · %d ya estaban · %d faltan · %d fallos"
            % (
                done,
                "escritos" if args.aplicar else "por escribir (SIMULACION)",
                plan.already,
                len(plan.missing),
                len(plan.broken),
            )
        )
        last = is_last_chance(card, now)
        if plan.missing and not last:
            print(
                "  Lo que falta se reintenta el %s."
                % next_pass(now).strftime("%Y-%m-%d %H:%M UTC")
            )
        if plan.broken or (plan.missing and last):
            red = True
    if red:
        print()
        print(
            "ROJO: hay pronosticos sin congelar (lo demas, guardado si iba con --aplicar). "
            "A mano: scripts/congelar_pronosticos.py."
        )
    return 1 if red else 0


if __name__ == "__main__":
    raise SystemExit(main())
